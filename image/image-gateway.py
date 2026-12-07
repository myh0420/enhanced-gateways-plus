#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
image-gateway - 图片生成本地网关 (默认 127.0.0.1:8798)
=====================================================
仿 free-llm-gateway 架构, 但只做「文生图 / 图生图」一件事:

- 对外暴露 OpenAI 兼容端点:  POST /v1/images/generations
- 内部池化多个上游组 (组 -> 模型成员 -> 凭证池)
- 任一环节 429 / 5xx / 队列满 / 网络错 -> 冷却该 key -> 自动切下一个重放
- 全部耗尽 -> 立即 429 (含 attempts 详情)
- 生成结果自动落盘到 outputs/images/, 响应里附带本地路径与本地 URL

与视频网关 (video-gateway.py) 完全分离: 独立进程、独立端口、独立配置、
独立日志与统计, 互不干扰 —— 某一个挂了不影响另一个。

零第三方依赖: 纯标准库。
"""

import json
import logging
import os
import sys
import re
import time
import uuid
import base64
import threading
import datetime
import urllib.parse
import socket
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# ---- 公共模块 (gateways/shared): gw_core / novai_quota ----
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_DIR = os.path.abspath(os.path.join(_HERE, "..", "shared"))
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

import gw_core
import imgshrink          # 参考图压缩 (与视频网关共用 shared/imgshrink.py)
import async_push as AP   # 异步任务 + 主动回调 (与视频网关共用 shared/async_push.py)
import host_guard         # 主备域名守卫 (agnes 主域名被阻断时自动切备用)
gw_core.set_base_dir(_HERE)          # 配置/输出/日志都落在本网关目录

# ---- NovAI 跨网关每日免费额度 (文本 + 图片共享 10/天) ----
_NOVAI_DIR = _SHARED_DIR
import novai_quota as NOVAI

# ---- 活动追踪: 供控制面板实时查看「正在处理什么 / 每一步发生了什么」----
try:
    import activity as _activity_mod
    ACT = _activity_mod.ActivityLog(service="image")
except Exception:                      # 追踪失败绝不能影响网关本体
    _activity_mod = None
    ACT = None

if ACT is not None:
    try:
        import gw_core
        gw_core.bind_activity(ACT)
    except Exception:
        pass

# ---- Enhanced Gateways 分层骨架 (../core): 端口 / 路由注册表 / 缓存 / 事件 ----
_EG_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if not os.path.isdir(os.path.join(_EG_ROOT, "core")):
    _EG_ROOT = os.getcwd()
if _EG_ROOT not in sys.path:
    sys.path.insert(0, _EG_ROOT)
import core as EG
from core import routing as EG_ROUTE
from core.router import Router
from core.middleware import RequestContext, get_pipeline

CFG = {}
LOG = None
CD = gw_core.Cooldown()

# 临时性失败类别: 上游只是「现在忙」, 冷却后应自动恢复, 不算不可用
TRANSIENT_KINDS = ("queue_full", "cooldown", "rate_limited", "server_error")

# ---------------------------------------------------------------- 请求内等待重试 (默认关, 零副作用)
_RETRIE = {}          # group name -> {enabled/budget_sec/max_retries/interval}
_RETRIE_LOCK = threading.Lock()


def _cfg_group_retry(gname):
    """从磁盘 CFG["groups"] 列表里找指定组的 retry 段 (组级配置真实位置)。"""
    for g in CFG.get("groups") or []:
        if isinstance(g, dict) and g.get("name") == gname:
            return g.get("retry") or {}
    return {}


def _retry_cfg(gname):
    """取某组的内部重试配置; 无则返回 None (退回原行为)。

    优先级: 面板热更新(_RETRIE) > 磁盘 CFG。
    面板下发的每项都是 base+group 合并后的最终值;
    {"enabled": False} 哨兵表示显式关闭, 阻止回落到磁盘 CFG。
    """
    with _RETRIE_LOCK:
        hot = dict(_RETRIE[gname]) if gname in _RETRIE else None
    if hot is not None:
        if not hot.get("enabled"):
            return None
        return hot
    base = CFG.get("_retry") or {}
    override = _cfg_group_retry(gname)
    enabled = bool(base.get("enabled") or override.get("enabled"))
    if not enabled:
        return None
    return {
        "enabled": True,
        "budget_sec": int(override.get("budget_sec") or base.get("budget_sec") or 90),
        "max_retries": int(override.get("max_retries") or base.get("max_retries") or 3),
        "interval": float(override.get("interval") or base.get("interval") or 5),
    }


def update_retry_config_for_group(group_name, enabled, budget_sec, max_retries, interval):
    """被 /admin/settings 调用, 更新内存中的内部重试配置 (运行时立即生效)。"""
    with _RETRIE_LOCK:
        if enabled:
            _RETRIE[group_name] = {
                "enabled": True,
                "budget_sec": int(budget_sec or 90),
                "max_retries": int(max_retries or 3),
                "interval": float(interval or 5),
            }
        else:
            _RETRIE[group_name] = {"enabled": False}   # 哨兵: 显式关闭


KEY_STATS = None
USG = None
START_TS = int(time.time())
CONFIG_PATH = gw_core.path_of("image-config.json")
PID_PATH = gw_core.path_of("image-gateway.pid")

_GROUP_LOCKS = {}
_LOCKS_GUARD = threading.Lock()


def _group_sem(gname):
    """返回用于该组的并发信号量(Lock=count=1, Semaphore=N 允许多个并行)."""
    with _LOCKS_GUARD:
        if gname not in _GROUP_LOCKS:
            mc_raw, members_count = 0, 1
            for g in CFG.get("groups", []):
                if g.get("name") == gname:
                    mc_raw = int((g.get("rate_limit") or {}).get("max_concurrency", 0) or 0)
                    members_count = len(g.get("members", []))
                    break
            else:
                mc_raw, members_count = 0, 1
            mc = mc_raw if mc_raw >= 1 else min(members_count, 6) if members_count > 0 else 1
            _GROUP_LOCKS[gname] = threading.Semaphore(mc) if mc > 1 else threading.Lock()
        return _GROUP_LOCKS[gname]


# 向后兼容旧名(有外部调用方引用 _group_lock 的地方不用改)
_group_lock = _group_sem


def _post_success_cooldown(g, mk):
    """用过后按模型级窗口冷却 (UnoRouter 等按模型限速的免费图池).

    图片每模型每账户 1 张/60 分钟 -> post_success_cooldown_sec=3600 冷却该模型,
    下次请求自动换下一个可用模型, 实现"按模型轮换". 未配置该字段的组 -> no-op.
    """
    psc = g.get("post_success_cooldown_sec")
    if psc:
        CD.set(mk, int(psc), "post-success window (per-model free limit)")


def _log_fmt(msg, a):
    """把 (msg, args) 先安全格式化; 不匹配返回 None, 由调用方降级。
    自己格式化而不是交给 logging: ①格式串写错永远不会变异常
    ②不会在 stderr 刷 "--- Logging error ---" 噪音。"""
    if not a:
        return msg
    try:
        return msg % (a[0] if len(a) == 1 else tuple(a))
    except Exception:
        return None


def _emit(level, msg, a):
    if not LOG:
        return
    s = _log_fmt(msg, a)
    try:
        if s is None:
            LOG.log(level, "%s | args=%r", msg, a)
        else:
            LOG.log(level, s)      # 传已格式化字符串, logging 不再做 % 运算
    except Exception:
        pass


def log(msg, *a):
    """写 INFO 日志。**任何情况下都不抛异常** —— 日志只是旁路, 不能因为它
    把一次本来能成的请求变成 500。"""
    _emit(logging.INFO, msg, a)


def logw(msg, *a):
    """写 WARNING 日志, 语义同 log() (绝不抛异常)。"""
    _emit(logging.WARNING, msg, a)


def _prepare_neg_for_member(d, g, m=None):
    """智能处理 negative_prompt：支持其的源透传；不支持的源把 negative 拼入 prompt。

    避免像 agnes text image queue 那样收到 negative_prompt 直接 400 拒单。
    成员/组显式标注 supports_negative_prompt=false 时走拼接路径，其它源一律透传。
    无 negative_prompt 时此函数为 no-op。
    """
    neg = d.pop("negative_prompt", None)
    if not neg:
        return d
    # 决定是否透传：优先看成员级，再看组级，都没标则默认透传
    supports_neg = (
        (m and m.get("supports_negative_prompt") is not None and m.get("supports_negative_prompt"))
        or (g.get("supports_negative_prompt") is not None and g.get("supports_negative_prompt"))
    )
    if supports_neg:
        d["negative_prompt"] = neg
        return d
    # 不支持就把 negative 追加到 prompt 尾部，由模型自己消化
    existing = str(d.get("prompt", "")).strip()
    merged = (existing + "; " + str(neg)).strip()
    d["prompt"] = merged
    log("negative_prompt 已并入 prompt (不支持负向的源 %s): %s",
        g.get("name"), merged[:120])
    return d


# 与图生图无关、任何组都可以安全透传的可选字段
COMMON_EXTRA_KEYS = ("negative_prompt", "seed", "style", "prompt_extend", "watermark")


def _extra_params_for(payload, applied=False, packed=False):
    """挑选可透传给上游的可选参数。

    - COMMON_EXTRA_KEYS: 无条件透传（有值才发）
    - strength / denoising_strength: 只有在真的带了参考图时才发。
      否则调用方顺手带的 strength=0.6 会把文生图队列打成 400
      （agnes: "strength is not supported by text image queue"），
      进而触发整组冷却，表现为"卡死/失联"。
    - image / image_url / init_image: 组配置了 img2img 契约时（packed=True）
      参考图已经打包进 extra_body.image，这里不能再发顶层字段，避免重复。

    applied: 参考图已成功打包进上游契约字段
    packed : 该组走 pack_img2img 契约（参考图由契约字段承载）
    """
    out = {}
    for k in COMMON_EXTRA_KEYS:
        v = payload.get(k)
        if v is not None:
            out[k] = v
    has_ref = bool(applied) or any(payload.get(k) for k in ("image", "image_url", "init_image"))
    if has_ref:
        for k in ("strength", "denoising_strength"):
            v = payload.get(k)
            if v is not None:
                out[k] = v
        if not packed:
            for k in ("image", "image_url", "init_image"):
                v = payload.get(k)
                if v is not None:
                    out[k] = v
    return out


def _drop_declared_params(d, g, m=None):
    """按配置里声明的 drop_params 剥离字段 (组级 + 成员级取并集)。

    这是给"某家上游又多了个不认的字段"留的配置级兜底, 不用改代码。
    """
    names = []
    for src in ((g or {}).get("drop_params"), (m or {}).get("drop_params")):
        if src:
            names.extend([x for x in src if isinstance(x, str)])
    for k in names:
        d.pop(k, None)
    return d


# ---------------------------------------------------------------- 候选构建
def build_candidates(model_filter=None):
    """
    构建有序候选: 组 x 成员 x 凭证。
    model_filter 非空时只保留该模型名的成员。
    """
    cands = []
    # 停用判断统一走 core.availability (与 /v1/models、/status 同源)
    for g in EG.active_groups(CFG.get("groups", [])):
        creds = gw_core.build_credential_list(g, LOG)
        if not creds:
            log("组 %s 无可用凭证, 跳过", g.get("name"))
            continue
        for m in EG.active_members(g):
            if model_filter and m.get("model") != model_filter:
                continue
            for key_id, key_val, fallback in creds:
                m2 = dict(m)
                m2["_group"] = g
                m2["_key"] = key_val
                m2["_key_id"] = key_id
                m2["_fallback_model"] = fallback
                cands.append(m2)

    def sort_key(m):
        # 优先级以成员 order 为准; key_id 只在 order 相同时作次级排序 ——
        # 否则凭证 id 的字典序 ("anon" < "main") 会盖过业务上的优先级.
        return (
            int(m.get("order", 99)),
            m.get("_key_id", ""),
            m.get("model", ""),
        )

    cands.sort(key=sort_key)
    return cands


# ---------------------------------------------------------------- 落盘
def _ext_from_url(url, fallback=".png"):
    try:
        path = urllib.parse.urlparse(url).path
        ext = os.path.splitext(path)[1].lower()
        return ext if ext in (".png", ".jpg", ".jpeg", ".webp", ".gif") else fallback
    except Exception:
        return fallback


def save_image(url, b64, prompt, output_dir, abbr=""):
    """把上游返回的图片落盘。返回 (ok, local_path_or_error, filename)。
    abbr 非空时拼到文件名里, 便于一眼看出是哪个模型生成的。"""
    try:
        os.makedirs(output_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        short = uuid.uuid4().hex[:6]
        prefix = (abbr + "-") if abbr else ""
        if b64:
            ext = ".png"
            filename = f"img-{prefix}{stamp}-{short}{ext}"
            dest = os.path.join(output_dir, filename)
            with open(dest, "wb") as f:
                f.write(base64.b64decode(b64))
            return True, dest, filename
        if url:
            ext = _ext_from_url(url)
            filename = f"img-{prefix}{stamp}-{short}{ext}"
            dest = os.path.join(output_dir, filename)
            ok, info = gw_core.download_to_file(url, dest, timeout=300, log=LOG)
            return (ok, dest if ok else info, filename if ok else "")
        return False, "上游未返回 url 或 b64_json", ""
    except Exception as e:
        return False, f"{type(e).__name__}: {e}", ""


# ---------------------------------------------------------------- 主流程
def _build_get_url(base, ep, member, group, payload, prompt, size, n):
    """构造 GET 直连上游的 URL (Pollinations 风格: prompt 走路径, 其余走查询串)。"""
    parts = str(size or "").lower().split("x")
    w = parts[0] if parts and parts[0].isdigit() else "1024"
    h = parts[1] if len(parts) > 1 and parts[1].isdigit() else "1024"
    vals = {
        "prompt": prompt,
        "model": member.get("model"),
        "width": w,
        "height": h,
        "seed": payload.get("seed"),
        "negative_prompt": payload.get("negative_prompt"),
    }
    _prepare_neg_for_member(vals, group, member)
    path = ep
    for k, v in vals.items():
        if v is None:
            continue
        path = path.replace("{%s}" % k, urllib.parse.quote(str(v), safe=""))
    params = {}
    for k, src in (member.get("query_map") or group.get("query_map") or {}).items():
        v = vals.get(src)
        if v not in (None, ""):
            params[k] = v
    for k, v in (group.get("default_params") or {}).items():
        params.setdefault(k, v)
    url = base + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def _sniff_ext(data):
    """按魔数判断图片格式, 避免所有二进制都存成 .png。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return ".png"


def save_bytes(data, prompt, output_dir, abbr=""):
    """把上游直接返回的图片字节流落盘。返回 (ok, local_path_or_error, filename)。
    abbr 非空时拼到文件名里, 便于一眼看出是哪个模型生成的。"""
    try:
        os.makedirs(output_dir, exist_ok=True)
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        short = uuid.uuid4().hex[:6]
        prefix = (abbr + "-") if abbr else ""
        filename = f"img-{prefix}{stamp}-{short}{_sniff_ext(data)}"
        dest = os.path.join(output_dir, filename)
        with open(dest, "wb") as f:
            f.write(data)
        return True, dest, filename
    except Exception as e:
        return False, f"{type(e).__name__}: {e}", ""


# ---------------------------------------------------------------- 主流程
class ImageResolveError(Exception):
    """参考图无法归一化为 data URI 时抛出 (本地路径不存在 / URL 下载失败 / 非图片)。"""


def _sniff_ext_bytes(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return ".png"


# ---------------------------------------------------------------- 参考图预处理
# 上游对请求体大小敏感: agnes 收到 ~1MB 以上的 base64 参考图会直接断连
# (WinError 10053 / 502), 表现为"图生图偶发失败"。压缩实现在 shared/imgshrink.py
# (图片/视频网关共用), 这里只做配置读取与日志转接。
def _ref_limits():
    return imgshrink.resolve_limits(CFG)


def prep_ref_image(data, ext, enabled=True):
    """把参考图压到配置上限内, 返回 (bytes, ext)。

    规则: 未超标 -> 原样返回(不打开图像, 零开销); 超标 -> 等比缩边 + 递减质量重编码;
    任何异常 -> 回退原图(压缩只是优化, 绝不能把请求弄挂)。
    """
    return imgshrink.shrink_image_bytes(data, ext, _ref_limits(), enabled, log, logw)


def _to_data_uri(data, ext, enabled=True):
    """原始字节 -> data URI (先过参考图压缩)。"""
    data, ext = prep_ref_image(data, ext, enabled)
    if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
        ext = _sniff_ext_bytes(data)
    mime = "jpeg" if ext in (".jpg", ".jpeg") else ext[1:]
    return "data:image/%s;base64,%s" % (mime, base64.b64encode(data).decode())


def _download_bytes(url, timeout=60):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": "gateway-img2img/1.0"})
    # 强制绕过系统代理（HTTP_PROXY/HTTPS_PROXY）
    proxy_handler = urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(proxy_handler)
    with opener.open(req, timeout=timeout) as r:
        return r.read()


def _resolve_image(src, compress=True):
    """把单个 image 源归一化为 data URI:
    data URI 透传 / 裸 base64 包 URI / 本地绝对路径读文件编码 / http(s) URL 下载编码。
    超标的参考图会先压缩 (< 配置 reference_image.max_kb), 未超标的原样透传。
    失败抛 ImageResolveError。"""
    lim = _ref_limits()
    max_bytes = max(64, int(lim.get("max_kb", 700))) * 1024
    shrink_on = compress and bool(lim.get("compress", True))
    if src.startswith("data:"):
        if not src.startswith("data:image/"):
            raise ImageResolveError("data URI 必须是图片类型: %s" % src[:48])
        head, sep, b64 = src.partition(",")
        if not sep or ";base64" not in head:
            return src                     # 极少见的非 base64 data URI, 原样透传
        # 快路径: base64 估重未超标 -> 不解码不重编码
        if not shrink_on or len(b64) * 3 // 4 <= max_bytes:
            return src
        try:
            data = base64.b64decode(b64, validate=False)
        except Exception:
            return src
        return _to_data_uri(data, _sniff_ext_bytes(data), compress)
    if src.startswith("http://") or src.startswith("https://"):
        try:
            data = _download_bytes(src)
        except Exception as e:
            raise ImageResolveError("参考图 URL 下载失败: %s (%s)" % (src[:60], e))
        return _to_data_uri(data, _sniff_ext_bytes(data), compress)
    # 本地路径? (绝对路径 / 含反斜杠 / 以 / ./ ../ 开头; 其余才当作裸 base64)
    # 注意: 不能用 "/" 字符判断, 标准 base64 本身也含 "/". 用 isabs 兼容 Windows 正斜杠绝对路径.
    looks_like_path = (os.path.isabs(src) or (os.sep in src) or
                       src.startswith(("/", "./", "../")))
    if looks_like_path:
        if not os.path.isfile(src):
            raise ImageResolveError("本地参考图不存在: %s" % src)
        try:
            with open(src, "rb") as f:
                data = f.read()
        except Exception as e:
            raise ImageResolveError("本地参考图读取失败: %s (%s)" % (src, e))
        ext = os.path.splitext(src)[1].lower()
        if ext not in (".png", ".jpg", ".jpeg", ".webp", ".gif"):
            ext = _sniff_ext_bytes(data)
        return _to_data_uri(data, ext, compress)
    # 裸 base64
    try:
        data = base64.b64decode(src, validate=False)
    except Exception:
        raise ImageResolveError(
            "无法识别的 image 值 (非 data URI / URL / 本地路径 / base64): %s" % src[:60])
    ext = _sniff_ext_bytes(data)
    return _to_data_uri(data, ext, compress)


def pack_img2img(payload, img2img_cfg):
    """
    Agnes 等图生图契约适配: 把 OpenAI 风格 image / image_url 字段统一收集并
    归一化为 data URI 数组 (支持本地绝对路径 / http(s) URL / 裸 base64 / data URI),
    按配置映射到目标字段 (支持 "extra_body.image" 嵌套)。
    返回 None 表示无图; 否则 (parent_key, leaf_key_or_None, value):
      - leaf_key 为 None  -> 直接 fwd[parent_key] = value
      - leaf_key 有值    -> fwd[parent_key][leaf_key] = value (嵌套)
    若所有参考图都无法解析则抛 ImageResolveError (由调用方转 400)。
    """
    field = img2img_cfg.get("field", "image")
    as_array = img2img_cfg.get("as_array", False)
    srcs = img2img_cfg.get("collect_from", ["image", "image_url"])
    # 单次请求可关闭参考图压缩 (排障/对比画质时用): "ref_image_compress": false
    compress = payload.get("ref_image_compress") is not False
    imgs = []
    errs = []
    for sk in srcs:
        raw = payload.get(sk)
        if raw is None:
            continue
        items = raw if isinstance(raw, list) else [raw]
        for it in items:
            if isinstance(it, dict):
                # OpenAI image_url 字典: {"url": "data:..."} 或 {"b64_json": "..."}
                it = it.get("url") or it.get("b64_json") or ""
            if not isinstance(it, str) or not it.strip():
                continue
            try:
                imgs.append(_resolve_image(it.strip(), compress))
            except ImageResolveError as e:
                errs.append(str(e))
    if not imgs:
        if errs:
            raise ImageResolveError("; ".join(errs))
        return None
    if errs:
        # 部分参考图解析失败: 记录但不阻断 (混合多图时个别失效)
        log("WARN 部分参考图解析失败已忽略: %s", "; ".join(errs)[:200])
    val = imgs if as_array else imgs[0]
    if "." in field:
        parent, leaf = field.split(".", 1)
        return parent, leaf, val
    return field, None, val


# ---------------------------------------------------------------- 单成员单次尝试
# 2026-12-07 重构 (方案第 15 条):
# 原来「成员筛选 -> 发请求 -> 判成功 -> 落盘 -> 失败归类」这套逻辑在 handle_image
# 里被复制了两份 —— 首轮遍历一份、预算内重试轮一份, 合计约 400 行。两份已经漂移出
# 真 bug, 而不是单纯的重复:
#   · 重试轮成功分支里 `saved` 从未定义 (只在首轮 200 分支内创建) -> NameError 被
#     外层 except 捕获 -> 上游明明出图成功却被记成 "exception" 并冷却 30 秒, 图丢了;
#   · 重试 GET 成功时 local_url 被拼成 tuple -> 回给调用方的是个数组;
#   · 重试 GET 失败走完归类后又执行一次归类+追加 -> 同一次失败在 attempts 里出现两条;
#   · GET 失败分支 KEY_STATS 记了两次。
# 现在收敛成: 一个成员 = 一次 _attempt_member() 调用, 返回结构化结果, 两条路径共用。

def _local_file_url(fname):
    return "http://%s:%s/files/%s" % (CFG.get("host", "127.0.0.1"),
                                      CFG.get("port", 8798), fname)


def _member_target(g, m):
    """成员 -> (组名, 成员键, base_url, endpoint, 上游形态, 请求头)"""
    gname = g.get("name")
    mk = gw_core.member_key(gname, m["model"], m.get("_key_id"))
    base = (g.get("base_url") or "").rstrip("/")
    shape = m.get("kind") or g.get("kind") or "openai"
    ep = m.get("endpoint") or g.get("endpoint")
    if not ep:
        # comfyui 形态的默认端点是 SD WebUI 的 text2img, 不是 OpenAI 的 generations
        ep = "/sdapi/v1/text2img" if shape == "comfyui" else "/images/generations"
    if not ep.startswith("/"):
        ep = "/" + ep
    headers = {"Content-Type": "application/json"}
    if m.get("_key"):
        headers["Authorization"] = "Bearer %s" % m["_key"]
    for k, v in (g.get("extra_headers") or {}).items():
        headers[k] = v
    return gname, mk, base, ep, shape, headers


def _cd_reason(kind, status):
    return {
        "auth_error": "auth %s",
        "queue_full": "queue full %s",
        "rate_limited": "rate limited %s",
        "model_not_found": "model not found %s",
        "server_error": "server error %s",
        "invalid_request": "client error %s",
    }.get(kind, "http %s") % status


def _classify_failure(status, body, headers, cds):
    """上游失败归类 -> (kind, 冷却秒数, 响应片段)。首轮与重试轮共用, 避免两套判断漂移。"""
    snippet = (body or "")[:300]
    if gw_core.is_auth_error(status, body):
        return "auth_error", cds["auth"], snippet
    if gw_core.is_queue_full(status, body):
        return "queue_full", cds["queue_full"], snippet
    if gw_core.is_rate_limited(status, body):
        return "rate_limited", gw_core.get_retry_after(headers, cds["rl"], body), snippet
    if gw_core.is_model_not_found(status, body):
        return "model_not_found", 1800, snippet
    if gw_core.is_server_error(status):
        return "server_error", cds["se"], snippet
    if 400 <= status < 500:
        return "invalid_request", cds["bad"], snippet
    return "network_error", cds["se"], snippet


def _build_comfyui_body(m, g, ctx):
    """ComfyUI / SD-WebUI 的请求体 (低显存默认值: 512x512, steps=15)"""
    payload = ctx["payload"]
    comfy_cfg = g.get("comfyui_config", m.get("comfyui_config", {}))
    fwd = {
        "prompt": ctx["prompt"],
        "negative_prompt": payload.get("negative_prompt") or comfy_cfg.get("negative_prompt") or "",
        "width": payload.get("width") or comfy_cfg.get("width") or 512,
        "height": payload.get("height") or comfy_cfg.get("height") or 512,
        "steps": payload.get("steps") or comfy_cfg.get("steps") or 15,
        "sampler_name": comfy_cfg.get("sampler_name") or "Euler a",
        "scheduler": comfy_cfg.get("scheduler") or "normal",
        "cfg_scale": payload.get("cfg_scale") or comfy_cfg.get("cfg_scale") or 7.0,
        "seed": payload.get("seed") or -1,
        "batch_size": ctx["n"],
        "n_iter": 1,
    }
    for k in ("override_settings", "alwayson_scripts"):
        if comfy_cfg.get(k) is not None:
            fwd[k] = comfy_cfg[k]
    # img2img: 透传 image/strength, 让适配层切到 LoadImage 路径。
    # A1111/SwinIO 用 "image" (base64 或 data URL) 与 "strength" (0..1 去噪强度)。
    # 多参考图不是 A1111 的标准字段, 这里只传第一张, 由适配层自行决定怎么用。
    for _k in ("image", "strength"):
        if payload.get(_k) is not None:
            fwd[_k] = payload.get(_k)
    return fwd


def _build_openai_body(m, g, ctx):
    """OpenAI 风格请求体: 用户传参优先, 补默认/组级/成员级, 最后剔除上游不认的字段。
    可能抛 ImageResolveError (参考图解析失败), 由调用方转成 400。"""
    payload = ctx["payload"]
    fwd = {"model": m["model"], "prompt": ctx["prompt"], "n": ctx["n"]}
    if m.get("supports_size", True):
        fwd["size"] = ctx["size"]
    if ctx["response_format"] and m.get("supports_response_format", False):
        fwd["response_format"] = ctx["response_format"]

    img2img_cfg = g.get("img2img")
    img2img_applied = False
    if img2img_cfg:
        # 该组有自定义图生图契约 (如 Agnes: extra_body.image 数组)
        res = pack_img2img(payload, img2img_cfg)
        if res:
            fld, leaf, val = res
            if leaf:
                fwd.setdefault(fld, {})[leaf] = val
            else:
                fwd[fld] = val
            img2img_applied = True
    # 图生图专属字段只在真带了参考图时才发
    fwd.update(_extra_params_for(payload, img2img_applied, packed=bool(img2img_cfg)))
    for k, v in (g.get("default_params") or {}).items():
        fwd.setdefault(k, v)
    fwd = gw_core.apply_request_overrides(fwd, m)   # 成员级参数覆写
    _prepare_neg_for_member(fwd, g, m)              # 上游不认的负向提示词在发送前剔除
    _drop_declared_params(fwd, g, m)                # 组/成员声明的 drop_params
    return fwd


def _save_items(items, ctx, abbr):
    """把上游返回的 data[] 全部落盘, 返回 saved[] (单张失败不影响其它张)"""
    saved = []
    for it in items:
        ok, path, fname = save_image(it.get("url") or "", it.get("b64_json") or "",
                                     ctx["prompt"], ctx["outdir"], abbr)
        saved.append({"ok": ok, "url": it.get("url") or "",
                      "local_path": path if ok else "",
                      "file": fname if ok else "",
                      "local_url": _local_file_url(fname) if ok else "",
                      "error": "" if ok else path})
    return saved


def _ok_fail(mk, err, ctx, cost=0, detail=""):
    """上游 200 但内容不可用 (坏 JSON / 空 data / 落盘全失败): 短冷却, 不算"上游忙"。"""
    return {"attempt": {"member": mk, "status": 200, "error": err, "cost": cost,
                        "detail": detail, "transient": False},
            "cd": (ctx["cds"]["se"], err)}


def _succeed(m, gname, mk, abbr, data, saved, cost, ctx, detail):
    if KEY_STATS:
        KEY_STATS.record(mk, "ok")
    _post_success_cooldown(ctx["_g"], mk)
    log("OK via %s (%.2fs) -> %s", mk, cost, detail)
    if ctx["aid"]:
        ACT.relabel(ctx["aid"], "[%s] %s" % (abbr, m["model"]))
        ACT.finish(ctx["aid"], "success", served_by=mk, http_status=200)
    return {"resp": {
        "created": data.get("created", int(time.time())),
        "data": data.get("data") or [{"url": s["local_url"]} for s in saved if s["ok"]],
        "saved": saved,
    }, "via": {"via": mk, "group": gname, "model": m["model"], "cost_sec": cost},
        "cost": cost}


def _ok_openai(m, gname, mk, body, cost, ctx):
    abbr = gw_core.model_abbr(m)
    try:
        data = json.loads(body)
    except Exception:
        return _ok_fail(mk, "invalid json", ctx, cost)
    items = data.get("data") or []
    if not items:
        return _ok_fail(mk, "empty data", ctx, cost)
    saved = _save_items(items, ctx, abbr)
    if not any(s["ok"] for s in saved):
        return _ok_fail(mk, "all saves failed", ctx, cost, str(saved)[:300])
    first = next((s["local_path"] for s in saved if s["ok"]), "")
    return _succeed(m, gname, mk, abbr, data, saved, cost, ctx, first)


def _ok_comfyui(m, gname, mk, body, cost, ctx):
    abbr = gw_core.model_abbr(m)
    try:
        data = json.loads(body)
    except Exception:
        return _ok_fail(mk, "invalid json", ctx, cost)
    images_b64 = data.get("images") or []
    if not images_b64:
        return _ok_fail(mk, "empty images", ctx, cost)
    saved = []
    for b64 in images_b64:
        ok, path, fname = save_image("", b64, ctx["prompt"], ctx["outdir"], abbr)
        saved.append({"ok": ok, "url": "",
                      "local_path": path if ok else "",
                      "file": fname if ok else "",
                      "local_url": _local_file_url(fname) if ok else "",
                      "error": "" if ok else str(path)[:300]})
    if not any(s["ok"] for s in saved):
        return _ok_fail(mk, "all saves failed", ctx, cost, str(saved)[:300])
    ok_saved = [s for s in saved if s["ok"]]
    return _succeed(m, gname, mk, abbr,
                    {"data": [{"url": s["local_url"]} for s in ok_saved]},
                    saved, cost, ctx, "%d image(s)" % len(ok_saved))


def _ok_binary(m, gname, mk, raw, cost, ctx):
    abbr = gw_core.model_abbr(m)
    ok, path, fname = save_bytes(raw, ctx["prompt"], ctx["outdir"], abbr)
    if not ok:
        return _ok_fail(mk, "save failed", ctx, cost, str(path)[:300])
    local_url = _local_file_url(fname)
    return _succeed(m, gname, mk, abbr,
                    {"data": [{"url": local_url}]},
                    [{"ok": True, "url": "", "local_path": path, "file": fname,
                      "local_url": local_url, "error": ""}],
                    cost, ctx, path)


def _attempt_member(m, ctx):
    """
    对一个候选成员做一次尝试 (含发送前筛选 / 发送 / 判成功 / 落盘 / 失败归类)。
    返回 dict:
      sent     是否真的发出了上游请求 (用于 tried 计数)
      attempt  记入 attempts 的一条; 未发请求时是 cooldown / size_exceeds / novai_quota
      resp     成功时的响应体 (不含 _gateway.attempts, 由调用方补)
      fatal    (status, body) 需立刻原样返回调用方的硬错误 (参考图解析失败)
    """
    g = m["_group"]
    cds = ctx["cds"]
    out = {"sent": False, "attempt": None, "resp": None, "fatal": None}
    gname, mk, base, ep, shape, headers = _member_target(g, m)

    if not CD.available(mk):
        out["attempt"] = {"member": mk, "status": "cooldown",
                          "retry_in": round(CD.remaining(mk)),
                          "reason": CD.reason.get(mk, "")}
        return out

    # 请求分辨率超出模型 max_pixels 则跳过, 不发请求
    mp = int(m.get("max_pixels", 0) or 0)
    if mp > 0 and ctx["req_px"] > mp:
        out["attempt"] = {"member": mk, "status": "size_exceeds",
                          "error": "request %dx%d (%d px) exceeds model max_pixels %d"
                                   % (ctx["req_w"], ctx["req_h"], ctx["req_px"], mp),
                          "transient": False}
        return out

    # NovAI 图片组与文本共享每日 10 次: 每个请求 (每轮重试) 只预扣一次
    if gname == "novai-image" and not ctx["state"].get("novai"):
        ctx["state"]["novai"] = True
        okq, qmsg, _u, _l = NOVAI.reserve("text_image")
        if not okq:
            out["attempt"] = {"member": mk, "status": "novai_quota",
                              "error": qmsg, "transient": False}
            CD.set(mk, 1800, "novai daily quota exhausted")
            return out

    out["sent"] = True
    if ctx["aid"]:
        label = {"get_binary": " (GET 二进制流)", "comfyui": " (ComfyUI)"}.get(shape, "")
        ACT.step(ctx["aid"], "%s%s%s" % ("重试 " if ctx.get("retry") else "尝试 ", mk, label),
                 status="attempt")

    ctx["_g"] = g
    started = time.time()
    try:
        if shape == "get_binary":
            url = _build_get_url(base, ep, m, g, ctx["payload"], ctx["prompt"],
                                 ctx["size"], ctx["n"])
            log("%sGET %s", "retry " if ctx.get("retry") else "", url)
            with _group_lock(gname):
                status, raw, rh = gw_core.http_get_binary(url, headers, timeout=ctx["timeout"])
            cost = round(time.time() - started, 2)
            body = raw.decode("utf-8", "replace") \
                if isinstance(raw, (bytes, bytearray)) else str(raw)
            if status == 200 and raw:
                got = _ok_binary(m, gname, mk, bytes(raw), cost, ctx)
            else:
                got = None
        elif shape == "comfyui":
            url = base + ep
            fwd = _build_comfyui_body(m, g, ctx)
            log("%sPOST %s (ComfyUI)", "retry " if ctx.get("retry") else "", url)
            with _group_lock(gname):
                status, body, rh = gw_core.http_post_json(url, headers, fwd,
                                                          timeout=ctx["timeout"])
            cost = round(time.time() - started, 2)
            got = _ok_comfyui(m, gname, mk, body, cost, ctx) if status == 200 else None
        else:
            url = base + ep
            try:
                fwd = _build_openai_body(m, g, ctx)
            except ImageResolveError as e:
                out["fatal"] = (400, {"error": {"message": "参考图解析失败: " + str(e),
                                                "type": "invalid_request_error"}})
                return out
            log("%sPOST %s", "retry " if ctx.get("retry") else "", url)
            with _group_lock(gname):
                status, body, rh = gw_core.http_post_json(url, headers, fwd,
                                                          timeout=ctx["timeout"])
            cost = round(time.time() - started, 2)
            got = _ok_openai(m, gname, mk, body, cost, ctx) if status == 200 else None
    except Exception as e:
        cost = round(time.time() - started, 2)
        if LOG:
            LOG.warning("上游异常 %s: %s", mk, e)
        if ctx["aid"]:
            ACT.step(ctx["aid"], "异常 %s" % mk, status="attempt")
        CD.set(mk, cds["se"], "exception")
        if KEY_STATS:
            KEY_STATS.record(mk, "network_error")
        out["attempt"] = {"member": mk, "status": 0, "error": "exception",
                          "cost": cost, "detail": str(e)[:300], "transient": True}
        return out

    if got and got.get("resp") is not None:
        out["resp"] = got["resp"]
        out["via"] = got["via"]
        return out
    if got and got.get("attempt"):
        # 200 但内容不可用
        out["attempt"] = got["attempt"]
        cd_sec, reason = got["cd"]
        CD.set(mk, cd_sec, reason)
        return out

    # ---- 失败分类 ----
    kind, cd_sec, snippet = _classify_failure(status, body, rh, cds)
    CD.set(mk, cd_sec, _cd_reason(kind, status))
    if KEY_STATS:
        KEY_STATS.record(mk, kind)
    if LOG:
        LOG.warning("FAIL %s (%s, %s, %.2fs): %s", mk, kind, status, cost, snippet)
    # transient: 本次失败是否属于「暂时忙」(限流/队列满/5xx/网络抖动)。
    # 全部失败时据此区分 503(稍后重试) 与 429(真不可用)。
    out["attempt"] = {"member": mk, "status": status, "error": kind,
                      "kind": kind, "http_status": status,
                      "cost": cost, "detail": snippet,
                      "retry_in": round(cd_sec) if cd_sec else None,
                      "transient": (kind in TRANSIENT_KINDS
                                    or (status == 0 and gw_core.is_transient_network(body)))}
    return out


def handle_image(payload):
    """
    一次完整图片生成请求: 跨组轮询 -> 冷却切换 -> 落盘。
    返回 (status, response_dict, member_key)
    """
    cooldowns = CFG.get("cooldown_seconds", {})
    rl_cd = cooldowns.get("rate_limited", 60)
    se_cd = cooldowns.get("server_error", 30)
    auth_cd = cooldowns.get("auth_error", 3600)
    qf_cd = cooldowns.get("queue_full", 120)
    # 4xx 客户端/契约错误: 只做短暂冷却, 不能再按 1 小时封组。
    # 原因是这类错误多半是某个调用方多带了个上游不认的字段 (如 strength),
    # 冷却 1 小时会让同组的其它正常请求全部吃 429, 表现为"网关卡死"。
    bad_cd = cooldowns.get("invalid_request", 60)
    timeout = CFG.get("request_timeout_sec", 180)
    output_dir = CFG.get("output_dir") or gw_core.path_of("outputs", "images")
    output_dir = os.path.abspath(output_dir)  # 让 saved[].local_path 返回绝对路径

    prompt = (payload or {}).get("prompt", "")
    if not prompt or not str(prompt).strip():
        return 400, {"error": {"message": "缺少必填参数 prompt",
                               "type": "invalid_request_error"}}, None
    n = int((payload or {}).get("n", 1) or 1)
    n = max(1, min(8, n))
    size = (payload or {}).get("size", CFG.get("default_size", "1024x1024"))
    explicit_model = (payload or {}).get("model")
    response_format = (payload or {}).get("response_format")

    # 配置里的默认模型 (用户未显式指定时使用)
    default_model = CFG.get("default_model")
    user_model = explicit_model or default_model

    # 请求是否带参考图 (图生图)
    has_image = bool((payload or {}).get("image") or (payload or {}).get("image_url"))

    # 显式指定 model: 严格校验, 不存在直接 400 (绝不替换/降级到其它模型)
    if explicit_model and not build_candidates(model_filter=explicit_model):
        return 400, {"error": {"message": "指定的模型不存在或不支持: %s" % explicit_model,
                               "type": "invalid_request_error"}}, None

    # 候选池构建:
    #  - 显式 model           -> 严格限定该模型 (仅跨其多个 key 轮换), 硬错直返调用方
    #  - 未显式指定 (用默认):
    #      · default_model 当前可用(组启用且成员存在) -> 以它为首, 其余可用模型作 fallback 链
    #      · default_model 不可用(如组被禁用/成员缺失) -> 不硬失败, 退化为全可用候选池
    # 分成 head(首选段) / tail(fallback 段) 两段来构建, 是为了让后面的轮转只能
    # 在段内进行 —— head 一旦被转到 tail 后面, 「默认模型优先」就名存实亡。
    if explicit_model:
        head = build_candidates(model_filter=explicit_model)
        tail = []
    else:
        head = build_candidates(model_filter=default_model) if default_model else []
        seen = {c["model"] for c in head}
        # 其余有凭证的可用模型作为 fallback 链 (带参考图时下方会再按 img2img 过滤)
        tail = [c for c in build_candidates()
                if c["model"] not in seen and
                bool(c["_group"].get("credentials"))]
    cands = head + tail

    # 带参考图时, 任何情况下候选都必须是支持 img2img 的上游,
    # 否则会静默降级到纯文生图、丢掉参考图.
    if has_image:
        cands = [c for c in cands if c["_group"].get("img2img")]
        if not cands:
            return 400, {"error": {
                "message": "请求携带参考图, 但当前没有支持图生图 (img2img) 的上游可用",
                "type": "invalid_request_error"}}, None

    if not cands:
        return 503, {"error": {"message": "没有可用的上游组或凭证",
                               "type": "no_capacity"}}, None

    # 启动活动记录: 控制面板据此实时显示「正在处理的图片任务 + 每一步」
    # 未显式指定且默认模型不可用时, 用实际首候选模型, 避免标签误导
    _req_model = explicit_model or (cands[0].get("model") if cands else (default_model or ""))
    _req_abbr = gw_core.model_abbr({"model": _req_model}) if _req_model else ""
    _aid = None
    if ACT is not None:
        _aid = ACT.start("image",
                         ("[%s] %s" % (_req_abbr, _req_model)) if _req_model
                         else "图片生成",
                         prompt=(str(prompt)[:120] if prompt else ""),
                         candidates=len(cands))

    # Round-robin: counter 优先 (避免相同 prompt 固定打同组), 否则旧 hash。
    # 只在段内轮转: head 内部轮转 = 同一模型换 key (模型不变, 优先级不变);
    # tail 内部轮转 = 换 fallback 起点。绝不把 head 转到 tail 之后 ——
    # 旧实现旋转整个 cands, 会把在位的默认模型排到后面, 导致它一次都不被试。
    _rr_seed = (str(prompt)[:80] + "||" + str(user_model or "")).encode("utf-8", errors="replace")

    def _rotate(seq):
        if len(seq) < 2:
            return seq
        off = gw_core.rotation_offset(len(seq), salt="image:%s" % (user_model or ""))
        if off is None:
            off = int(hashlib.sha256(_rr_seed).hexdigest(), 16) % len(seq)
        return seq[off:] + seq[:off] if off else seq

    head = _rotate(head)
    tail = _rotate(tail)
    cands = head + tail

    attempts = []
    tried = 0

    # B: 解析请求分辨率像素(用于按模型像素上限筛选)
    req_w, req_h, req_px = gw_core.parse_size_pixels(size)

    # 单次尝试的上下文: 首轮与预算内重试轮共用同一份 (重试轮只改 retry/state 两个键)
    ctx = {
        "payload": payload, "prompt": prompt, "size": size, "n": n,
        "response_format": response_format, "timeout": timeout,
        "outdir": output_dir, "aid": _aid,
        "req_w": req_w, "req_h": req_h, "req_px": req_px,
        "cds": {"rl": rl_cd, "se": se_cd, "auth": auth_cd,
                "queue_full": qf_cd, "bad": bad_cd},
        # 单次请求内对 NovAI 只记账一次 (与文本共享 10/天)
        "state": {"novai": False},
        "retry": False,
    }

    for m in cands:
        res = _attempt_member(m, ctx)
        if res["fatal"]:
            return res["fatal"][0], res["fatal"][1], None
        if res["sent"]:
            tried += 1
        if res["resp"] is not None:
            res["resp"]["_gateway"] = dict(res["via"], attempts=attempts)
            return 200, res["resp"], res["via"]["via"]
        if res["attempt"]:
            attempts.append(res["attempt"])

    # 全部失败时区分语义:
    #   - 全是「队列满/限流/5xx/冷却中」-> 进入内部重试循环 (预算内)
    #   - 其它 (鉴权失败/配额耗尽/模型不存在) -> 429 真不可用
    retry_vals = [a.get("retry_in") for a in attempts
                  if a.get("transient")
                  and isinstance(a.get("retry_in"), (int, float))]
    all_congested = bool(attempts) and all(a.get("transient") for a in attempts)

    # 存在硬错误 (客户端错误 / 鉴权错误) 且并非整体拥塞 -> 把真实错误码返回调用方,
    # 不再伪装成 429/503 (避免调用方误以为成功或盲目重试).
    if not all_congested:
        hard = [a for a in attempts
                if a.get("kind") in ("invalid_request", "auth_error")]
        if hard:
            st = int(hard[0].get("http_status") or 400)
            etype = ("invalid_request_error"
                     if hard[0].get("kind") == "invalid_request"
                     else "auth_error")
            return st, {"error": {
                "message": (hard[0].get("detail") or "上游拒绝请求")[:500],
                "type": etype,
                "attempts": attempts,
            }}, None

    if all_congested:
        # 检查是否有组启用了内部重试 (预算内自动等待重放)
        retry_cfgs = {}
        for m_item in cands:
            gname = m_item["_group"].get("name")
            cfg = _retry_cfg(gname)
            if cfg and gname not in retry_cfgs:
                retry_cfgs[gname] = cfg

        if retry_cfgs:
            budget = min(c["budget_sec"] for c in retry_cfgs.values())
            max_retries_total = max(c["max_retries"] for c in retry_cfgs.values())
            interval = min(c["interval"] for c in retry_cfgs.values())
            log("all %d 候选临时失败, 启动预算 %ds 内部重试 (最多 %d 轮, 间隔 %ds)",
                tried, budget, max_retries_total, interval)
            attempt_rounds = 0
            deadline = time.monotonic() + budget
            while attempt_rounds < max_retries_total and time.monotonic() < deadline:
                # 等待最早的一个冷却到期 (最少 interval 秒)
                wait_secs = max(interval, min(retry_vals)) if retry_vals else interval
                sleep_end = time.monotonic() + wait_secs
                if sleep_end > deadline:
                    break
                time.sleep(max(0, sleep_end - time.monotonic()))
                # 重新构建候选 (CD 已随时间推进更新)
                extra = []
                if explicit_model:
                    extra = build_candidates(model_filter=explicit_model)
                elif default_model and build_candidates(model_filter=default_model):
                    extra = build_candidates(model_filter=default_model)
                else:
                    extra = build_candidates()
                seen_models = {c["model"] for c in cands}
                extra = [c for c in extra if c["model"] not in seen_models
                         and bool(c["_group"].get("credentials"))]
                # 只轮转新加入的 fallback 段, 不重排已有候选 ——
                # 重排整个列表会把默认模型从首位挤走 (与首轮的 _rotate 同理).
                extra = _rotate(extra)
                cands = cands + extra
                new_tried = 0
                more_attempts = []
                round_ctx = dict(ctx)
                round_ctx["retry"] = True
                # 每轮重试重新判定一次 NovAI 预扣 (上一轮可能已把当天额度用掉)
                round_ctx["state"] = {"novai": False}
                for m in cands:
                    res = _attempt_member(m, round_ctx)
                    if res["fatal"]:
                        return res["fatal"][0], res["fatal"][1], None
                    if res["sent"]:
                        new_tried += 1
                    if res["resp"] is not None:
                        res["resp"]["_gateway"] = dict(
                            res["via"], attempts=attempts + more_attempts)
                        tried += new_tried
                        return 200, res["resp"], res["via"]["via"]
                    if res["attempt"]:
                        more_attempts.append(res["attempt"])
                if new_tried == 0:
                    break
                tried += new_tried
                attempts.extend(more_attempts)
                retry_vals = [a.get("retry_in") for a in more_attempts
                              if a.get("transient") and isinstance(a.get("retry_in"), (int, float))]
                attempt_rounds += 1
                log("重试完成 %d/%d, 剩余预算 %.0fs", attempt_rounds, max_retries_total,
                    max(0, deadline - time.monotonic()))
            # 预算耗尽 → 返回原始 503
            retry_in = int(max(retry_vals)) if retry_vals else qf_cd
            if _aid:
                ACT.finish_with_keys(_aid, "failed", attempts=attempts,
                                     error="upstream congested (budget exhausted)")
            return 503, {
                "error": {
                    "message": "上游图片队列已满, 请 %d 秒后重试 (已尝试 %d 个, 重试 %d 轮)"
                               % (retry_in, tried, attempt_rounds),
                    "type": "upstream_queue_full",
                    "retry_after_sec": retry_in,
                    "attempts": attempts,
                }
            }, None

    # tried==0 说明所有候选都被"发请求之前"筛掉了, 要按原因分开回:
    #   1) 全在冷却中 -> 503 + retry_after_sec (调用方知道等多久, 不会盲等)
    #   2) 全因请求尺寸超模型上限被跳过 -> 400 (这是请求本身的问题, 不是上游挂了)
    if tried == 0 and cands:
        if attempts and all(a.get("status") == "cooldown" for a in attempts):
            keys = [gw_core.member_key(c["_group"].get("name"), c["model"], c.get("_key_id"))
                    for c in cands]
            best = CD.earliest(keys)
            wait = int(max(0.0, best[1] - time.monotonic())) if best else 0
            if LOG:
                LOG.warning("所有候选都在冷却中 (%d 个), 最早 %ds 后恢复", len(cands), wait)
            if _aid:
                ACT.finish_with_keys(_aid, "failed", attempts=attempts,
                                     error="all candidates cooling")
            return 503, {
                "error": {
                    "message": "所有图片上游都在冷却中, 请 %d 秒后重试" % wait,
                    "type": "upstream_cooling",
                    "retry_after_sec": wait,
                    "attempts": attempts,
                }
            }, None
        if attempts and all(a.get("status") == "size_exceeds" for a in attempts):
            if LOG:
                LOG.warning("请求分辨率 %dx%d 超出所有候选模型上限", req_w, req_h)
            if _aid:
                ACT.finish_with_keys(_aid, "failed", attempts=attempts,
                                     error="size exceeds all models")
            return 400, {
                "error": {
                    "message": "请求分辨率 %dx%d 超出所有可用模型的上限, 请调小后再试"
                               % (req_w, req_h),
                    "type": "invalid_request_error",
                    "attempts": attempts,
                }
            }, None

    if _aid:
        ACT.finish_with_keys(_aid, "failed", attempts=attempts,
                             error="all upstream unavailable")
    return 429, {
        "error": {
            "message": "所有图片上游均不可用 (已尝试 %d 个)" % tried,
            "type": "insufficient_quota",
            "attempts": attempts,
        }
    }, None


# ---------------------------------------------------------------- 响应封装
def status_payload():
    groups = []
    for g in EG.active_groups(CFG.get("groups", [])):
        creds = gw_core.build_credential_list(g)
        members = []
        for m in EG.active_members(g):
            states = []
            for key_id, key_val, _ in creds:
                mk = gw_core.member_key(g["name"], m["model"], key_id)
                states.append({
                    "key_id": key_id,
                    "key": gw_core.mask_key(key_val),
                    "available": CD.available(mk),
                    "cooldown_left": round(CD.remaining(mk)),
                    "reason": CD.reason.get(mk, ""),
                })
            members.append({
                "model": m.get("model"),
                "order": m.get("order"),
                "keys": states,
                "available": any(s["available"] for s in states),
            })
        groups.append({
            "name": g.get("name"),
            "base_url": g.get("base_url"),
            "endpoint": g.get("endpoint"),
            "credentials_total": len(creds),
            "members_total": len(members),
            "members_available": sum(1 for m in members if m["available"]),
            "key_ready": bool(creds),
        })
    return {
        "service": "image-gateway",
        "uptime_sec": int(time.time()) - START_TS,
        "host": CFG.get("host"),
        "port": CFG.get("port"),
        "output_dir": CFG.get("output_dir"),
        "default_model": CFG.get("default_model"),
        "total_members": sum(g["members_total"] for g in groups),
        "groups": groups,
        # 主备域名守卫的运行态: 每个组当前走哪个域名、探测是否通过
        "host_guard": host_guard.snapshot(),
        "key_stats": (KEY_STATS.stats if KEY_STATS else {}),
    }


def models_payload():
    created = START_TS
    out = []
    for g in EG.active_groups(CFG.get("groups", [])):
        creds = gw_core.build_credential_list(g)
        if not creds:
            continue
        for m in EG.active_members(g):
            out.append({
                "id": m.get("model"),
                "object": "model",
                "created": created,
                "owned_by": g.get("name"),
                "type": "image",
                "sizes": m.get("sizes", []),
                "capabilities": m.get("capabilities") or EG.derive_capabilities(m.get("model", "")),
            })
    return {"object": "list", "data": out}


# ---------------------------------------------------------------- HTTP 服务

# 客户端侧良性异常: 连接被对端中断 / 管道断开 / 读超时 / Win 10053/10054/10061.
# 这些不代表网关本身故障 (任务往往已提交成功), 不应刷整段 traceback 吓到用户.
_BENIGN_CONN_ERRORS = {10053, 10054, 10061, 10035, 10057}


def _is_benign_conn_exc(e):
    if isinstance(e, (ConnectionAbortedError, BrokenPipeError,
                      ConnectionResetError, ConnectionError, socket.timeout)):
        return True
    args = getattr(e, "args", None)
    if args and isinstance(args[0], int) and args[0] in _BENIGN_CONN_ERRORS:
        return True
    return False


class RobustServer(ThreadingHTTPServer):
    """过滤客户端侧良性连接异常, 避免 socketserver 把正常断连刷成整段 traceback."""

    def handle_error(self, request, client_address):
        import sys as _sys
        exc = _sys.exc_info()[1]
        if exc is not None and _is_benign_conn_exc(exc):
            return  # 客户端断开/读超时: 任务多已成功, 静默忽略
        # 真正的服务端错误: 保留默认行为 (打印栈便于排查)
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "image-gateway/1.0"

    def log_message(self, fmt, *args):
        if LOG:
            LOG.info("HTTP %s", fmt % args)

    # ---- 工具 ----
    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _send_bytes(self, code, data, ctype):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        try:
            self.wfile.write(data)
        except Exception:
            pass

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    # ---- 路由 (Enhanced: Registry 分发, 注册项见文件末尾 ROUTER) ----
    def do_GET(self):
        if not gw_core.check_inbound_auth(self, CFG.get("security")):
            return
        fn = ROUTER.dispatch("GET", self.path)
        if fn is None:
            self._send(404, {"error": {"message": "未知路径 %s" % self.path}})
            return
        try:
            fn(self, {"path": self.path})
        except Exception as e:
            # 500 必须留下堆栈, 否则事后只能靠猜
            if LOG:
                LOG.exception("GET %s 未捕获异常: %s", self.path, e)
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e),
                                       "type": "internal_error"}})

    def do_POST(self):
        if not gw_core.check_inbound_auth(self, CFG.get("security")):
            return
        fn = ROUTER.dispatch("POST", self.path)
        if fn is None:
            self._send(404, {"error": {"message": "未知路径 %s" % self.path}})
            return
        try:
            fn(self, {"path": self.path})
        except Exception as e:
            if LOG:
                LOG.exception("POST %s 未捕获异常: %s", self.path, e)
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e),
                                       "type": "internal_error"}})


# ---------------------------------------------------------------- 入口
def main():
    global CFG, LOG, KEY_STATS, USG

    if not os.path.exists(CONFIG_PATH):
        print(f"[错误] 配置文件不存在: {CONFIG_PATH}")
        sys.exit(1)

    CFG = gw_core.load_config(CONFIG_PATH)
    # Enhanced: 端口可配置化 (env > enhanced-config.json > 默认), 写回 CFG 保证一致
    EG.bootstrap_port("image", CFG)
    LOG = gw_core.init_log("image-gateway", CFG.get("log_path"))

    # 主备域名守卫: 组上配了 base_urls 才生效 (agnes 国际站主/备两域名)。
    # 只改内存里的 base_url, 不写回配置文件。
    try:
        host_guard.set_logger(LOG.info)
        host_guard.apply_all(CFG)
        host_guard.start_watcher(lambda: CFG)
    except Exception as _e:
        print("[host_guard] 初始化跳过: %r" % (_e,))

    host = CFG.get("host", "127.0.0.1")
    port = int(CFG.get("port", 8798))

    # 入站安全: 绑定地址校验 + 迁移告警
    _sec = CFG.get("security") or {}
    _ok, _reason = gw_core.validate_bind_host(host)
    if not _ok:
        LOG.error("安全: 拒绝绑定 %s:%d —— %s", host, port, _reason)
        print("[安全] 拒绝绑定 %s:%d —— %s" % (host, port, _reason))
        sys.exit(1)
    if not gw_core.is_loopback_host(host) and not (_sec.get("inbound_auth") or {}).get("enabled"):
        LOG.warning("安全告警: 网关绑定到非环回地址 %s 但未启用 inbound_auth, 同网设备可无密钥调用!", host)
        print("[安全告警] 网关绑定 %s 但未启用入站鉴权; 建议配置 security.inbound_auth 或改回 127.0.0.1" % host)

    stats_path = CFG.get("key_stats_path") or gw_core.path_of("image-key-stats.json")
    KEY_STATS = gw_core.KeyStats(stats_path)

    if not gw_core.enforce_single_instance(host, port, LOG):
        sys.exit(1)
    gw_core.write_pid(PID_PATH)

    total = sum(len(g.get("members", [])) for g in CFG.get("groups", []))
    LOG.info("=" * 64)
    LOG.info("图片网关  (image-gateway)")
    LOG.info("  端口 : %s:%d", host, port)
    LOG.info("  角色 : 文生图 / 图生图 (OpenAI 兼容 /v1/images/generations)")
    LOG.info("  PID  : %d", os.getpid())
    LOG.info("  时间 : %s", time.strftime("%Y-%m-%d %H:%M:%S"))
    LOG.info("  上游组: %d 个, 图片模型成员: %d 个",
             len(CFG.get("groups", [])), total)
    for g in CFG.get("groups", []):
        creds = gw_core.build_credential_list(g, LOG)
        LOG.info("  - %-14s %2d 模型, %d 凭证, key_ready=%s",
                 g.get("name"), len(g.get("members", [])), len(creds),
                 bool(creds))
    LOG.info("  输出目录: %s", CFG.get("output_dir"))
    LOG.info("=" * 64)
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW("图片网关 · 端口 %d · 文生图" % port)
    except Exception:
        pass

    # LAN 中继 (可选): 核心只绑环回, 跨机访问由中继承接
    _lan = (_sec.get("lan") or {})
    if _lan.get("enabled"):
        try:
            from lan_relay import start_relay
            start_relay(_lan, core_port=port, log=LOG)
        except Exception as _e:
            LOG.error("LAN 中继启动失败: %s", _e)

    # 异步回调: 启动即恢复「已完成但没推成功」的任务, 免得重启丢掉调用方在等的结果
    try:
        _rt = _async_rt()
        _n = AP.resume_pending(_rt["store"], _rt["pusher"], _async_log)
        LOG.info("  异步回调: %s, 同步预算 %ss, 恢复待推 %d 条",
                 "开启" if _rt["cfg"].get("enabled") else "关闭(仅收字段)",
                 _rt["cfg"].get("sync_budget_sec"), _n)
    except Exception as _e:
        LOG.error("异步回调初始化失败: %s", _e)

    srv = RobustServer((host, port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        LOG.info("收到中断信号, 网关关闭")
    finally:
        srv.server_close()
        try:
            if os.path.exists(PID_PATH):
                os.remove(PID_PATH)
        except Exception:
            pass


# ============================================================================
# Enhanced Gateways · 图片网关端点注册表 (Registry) + 请求管道 (缓存 / 观测)
#   业务内核 handle_image / save_image / pack_img2img 完全保持原样。
# ============================================================================
ROUTER = Router("image")


def _eg_send_result(h, rctx):
    data = json.dumps(rctx.body, ensure_ascii=False).encode("utf-8")
    try:
        h.send_response(rctx.status)
        h.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (rctx.headers or {}).items():
            h.send_header(k, str(v))
        h.send_header("Content-Length", str(len(data)))
        h.end_headers()
        h.wfile.write(data)
    except Exception:
        pass


def _eg_image_route_snapshot():
    """路由审计输入: 组/成员配置 + 配置的默认模型 (默认模型停用时会被换掉)。"""
    return {"groups": CFG.get("groups", []),
            "default_model": CFG.get("default_model")}


# ============================================================================
# 异步 + 主动回调 (2026-11-25)
#   背景: 调用方等 180s 就断, 而 request_timeout_sec=660 —— 图出来了却回传不回去。
#   契约: 请求可带 task_id / sync_callback_url / sync_callback_token / mode /
#         max_sync_seconds; 能同步就 200 (老行为逐字节不变), 不能就 202 + 后台 worker,
#         出图完成后网关主动 POST 回调, 图片以 base64 内嵌。
#   落点: 本文件只负责「图片特化」; 通用能力 (任务存储/推送/估时) 在 shared/async_push.py。
#   开关: image-config.json → async_callback (缺省 enabled=true, 不带回调字段时零副作用)。
# ============================================================================
_ASYNC = None


def _async_log(fmt, *a):
    if LOG:
        try:
            LOG.info(fmt, *a)
        except Exception:
            pass


def _async_rt():
    """惰性单例: 配置在 main() 里才加载, 路由第一次用到时再建。"""
    global _ASYNC
    if _ASYNC:
        return _ASYNC
    cfg = AP.load_cfg(CFG)
    base = os.path.join(_EG_ROOT, "enh_state")
    store = AP.TaskStore(os.path.join(base, "async-tasks", "image"),
                         cfg.get("poll_ttl_hours") or 24)
    lat = AP.LatencyBook(os.path.join(base, "async-latency-image.json"))
    pusher = AP.Pusher(store, cfg, log=_async_log)
    _ASYNC = {"cfg": cfg, "store": store, "latency": lat, "pusher": pusher}
    return _ASYNC


def _async_reset():
    """配置热更新后重建 (只换 cfg / 不丢已落盘任务)。"""
    global _ASYNC
    _ASYNC = None
    _async_rt()


def _async_accepted(rec, cfg):
    """202 响应体: 给调用方 task_id / 预计耗时 / 兜底轮询地址。绝不回显 token。"""
    view = AP.public_task(rec, cfg) or {}
    view["poll_url"] = "/v1/tasks/" + str(rec.get("task_id") or "")
    view["callback"] = {"mode": "once", "inline": True}
    return view


def _async_image_worker(tid, payload):
    """后台出图线程: 走与同步完全相同的管道 (缓存/路由/落盘), 只是不写 HTTP 响应。"""
    rt = _async_rt()
    store = rt["store"]
    store.update(tid, status="running", started_at=int(time.time()))
    t0 = time.time()
    status, body = 500, {}
    try:
        rctx = RequestContext("POST", "/v1/images/generations", "", payload,
                              component="image", handler=None)
        pipe = get_pipeline("image", route_fn=_eg_image_route_snapshot)
        pipe.run(rctx, _eg_image_invoke)
        status, body = rctx.status, rctx.body
    except Exception as e:
        import traceback
        LOG.error("异步出图崩溃 task=%s: %s\n%s", tid, e, traceback.format_exc())
        status, body = 500, {"error": {"message": "服务端内部错误: %s" % str(e)[:200],
                                       "type": "internal_error"}}
    cost = round(time.time() - t0, 2)
    model = (payload or {}).get("model") or CFG.get("default_model")
    try:
        paths, saved = [], []
        for s in (body.get("saved") or []):
            if isinstance(s, dict) and s.get("ok") and s.get("local_path"):
                paths.append(s["local_path"])
                saved.append({"file": s.get("file"), "local_path": s.get("local_path"),
                              "bytes": os.path.getsize(s["local_path"])
                              if os.path.isfile(s["local_path"]) else None})
        if status == 200 and paths:
            rt["latency"].observe(model, cost)
            store.update(tid, status="succeeded", finished_at=int(time.time()),
                         model=model, error=None,
                         result={"paths": paths, "saved": saved,
                                 "size": (payload or {}).get("size"),
                                 "cost_sec": cost,
                                 "gateway": body.get("_gateway") or {}})
            _async_log("异步出图完成 task=%s %.2fs -> %d 图, 准备回调", tid, cost, len(paths))
        else:
            err = ""
            if isinstance(body, dict):
                e = body.get("error")
                err = (e.get("message") if isinstance(e, dict) else str(e or "")) or ""
            if not err and status == 200:
                err = "出图返回 200 但没有落盘产物（saved[].local_path 缺失）"
            err = err or ("HTTP %s" % status)
            store.update(tid, status="failed", finished_at=int(time.time()),
                         model=model, error=err[:500])
            _async_log("异步出图失败 task=%s HTTP %s: %s", tid, status, err[:200])
    except Exception as e:
        store.update(tid, status="failed", finished_at=int(time.time()),
                     model=model, error=("结果写回失败: %s" % str(e))[:500])
    # 成败都要推: 调用方等着这条消息决定下一步
    rt["pusher"].submit(tid)


def _async_image_start(h, payload, spec, cfg):
    """异步分支入口: 幂等建任务 -> 起 worker -> 202。"""
    rt = _async_rt()
    store = rt["store"]
    tid = spec.get("task_id") or AP.gen_id("img")
    digest = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
    ).hexdigest()
    old = store.get(tid)
    if old:
        if old.get("request_digest") and old["request_digest"] != digest:
            h._send(409, {"error": {
                "message": "task_id 已存在且请求参数不同: %s" % tid,
                "type": "conflict"}})
            return
        if old.get("status") in AP.TERMINAL and old.get("result"):
            # 幂等重放: 直接给结果, 不再出图、不再推送
            view = AP.public_task(old, cfg) or {}
            view["poll_url"] = "/v1/tasks/" + tid
            h._send(200, view)
            return
        # 已排队 / 正在跑: 同一个 task 不重复起 worker
        h._send(202, _async_accepted(old, cfg))
        return
    est = AP.estimate_seconds(rt["latency"],
                              (payload or {}).get("model") or CFG.get("default_model"), cfg)
    rec = store.create(
        tid, kind="image",
        model=(payload or {}).get("model") or CFG.get("default_model"),
        requested_model=(payload or {}).get("model"),
        eta_seconds=int(est),
        request_digest=digest,
        callback={"url": spec["url"], "token": spec["token"]},
        result=None,
    )
    try:
        store.purge()
    except Exception:
        pass
    threading.Thread(target=_async_image_worker, args=(tid, payload),
                     name="eg-img-%s" % tid, daemon=True).start()
    _async_log("异步出图入队 task=%s model=%s 估时 %ss 预算 %ss",
               tid, rec.get("model"), est, AP.sync_budget(spec, cfg))
    h._send(202, _async_accepted(rec, cfg))


def _eg_image_invoke(model, payload):
    """Strategy: 复用业务内核 handle_image, 包装成管道要求的 (status, body)。"""
    p = dict(payload)
    p.pop("_eg_protocol", None)
    try:
        status, resp, mk = handle_image(p)
        EG_ROUTE.report_via(mk)
        return status, resp
    except Exception as e:
        import traceback
        LOG.error("handle_image crashed: %s\n%s", e, traceback.format_exc())
        return 500, {"error": {"message": "服务端内部错误: %s" % str(e)[:200],
                               "type": "internal_error"}}


def _eg_image_route(h, ctx):
    """文生图/图生图入口: 缓存 -> 上游 -> 写回。

    带 sync_callback_url 且判定「同步窗口内出不来」时改走 202 + 后台 worker + 回调。
    不带这三个字段时, 下面的同步路径与改动前逐字节一致。
    """
    payload = h._read_body()
    acfg = AP.load_cfg(CFG)
    spec = AP.parse_request(payload,
                            allow_private=bool(acfg.get("allow_private_callback", True)))
    if isinstance(spec, dict) and spec.get("error"):
        h._send(400, {"error": {"message": spec["error"], "type": "invalid_request_error"}})
        return
    if spec:
        # ★ 必须在进 Pipeline 之前剥掉: task_id / sync_callback_url 这些是网关自用的
        #   控制字段, 不是出图参数 —— 留着会混进 handle_image、上游 fwd 与审计日志。
        payload = AP.strip_fields(payload)
        if acfg.get("enabled"):
            rt = _async_rt()
            model = payload.get("model") or CFG.get("default_model")
            mode, _est = AP.decide(spec, rt["latency"], model, acfg)
            if mode == "async":
                _async_image_start(h, payload, spec, acfg)
                return
    rctx = RequestContext("POST", ctx["path"], "", payload,
                          component="image", handler=h)
    pipe = get_pipeline("image", route_fn=_eg_image_route_snapshot)
    pipe.run(rctx, _eg_image_invoke)
    # 学耗时: 只记真实上游调用的 cost_sec (缓存命中不记, 否则会把估时拉低到「总该同步」)
    try:
        gw = (rctx.body or {}).get("_gateway") if isinstance(rctx.body, dict) else None
        if rctx.status == 200 and isinstance(gw, dict) and gw.get("cost_sec"):
            _async_rt()["latency"].observe(payload.get("model") or CFG.get("default_model"),
                                           gw["cost_sec"])
    except Exception:
        pass
    _eg_send_result(h, rctx)


# ---------------------------------------------------------------- POST
ROUTER.post("/v1/images/generations", "/images/generations")(_eg_image_route)


# ---------------------------------------------------------------- 异步任务查询
@ROUTER.get("/v1/tasks/*")
def _eg_async_task_get(h, ctx):
    """兜底拉取: 回调丢了/调用方重启了, 也能按 task_id 取到同一份结果。

    支持 ?wait=<秒> 阻塞等待（最多 900s），方便习惯同步语义的调用方过渡。
    """
    parsed = urllib.parse.urlparse(ctx["path"])
    tid = urllib.parse.unquote(parsed.path[len("/v1/tasks/"):]).strip().strip("/")
    if not tid or "/" in tid:
        h._send(400, {"error": {"message": "task_id 非法", "type": "invalid_request_error"}})
        return
    rt = _async_rt()
    try:
        wait = int((urllib.parse.parse_qs(parsed.query).get("wait") or ["0"])[0] or 0)
    except Exception:
        wait = 0
    wait = max(0, min(wait, 900))
    deadline = time.time() + wait
    rec = rt["store"].get(tid)
    while rec and rec.get("status") not in AP.TERMINAL and time.time() < deadline:
        time.sleep(0.5)
        rec = rt["store"].get(tid)
    if not rec:
        h._send(404, {"error": {"message": "任务不存在或已过期: %s" % tid,
                               "type": "not_found"}})
        return
    view = AP.public_task(rec, rt["cfg"]) or {}
    view["poll_url"] = "/v1/tasks/" + tid
    h._send(200 if rec.get("status") in AP.TERMINAL else 202, view)


@ROUTER.get("/admin/async-tasks", exact=True)
def _eg_async_tasks_admin(h, ctx):
    """控制面板用: 最近异步任务的摘要（不含 base64 / token）。"""
    rt = _async_rt()
    out = []
    for r in rt["store"].list(limit=200):
        out.append({
            "task_id": r.get("task_id"), "kind": r.get("kind"),
            "status": r.get("status"), "model": r.get("model"),
            "created_at": r.get("created_at"), "finished_at": r.get("finished_at"),
            "eta_seconds": r.get("eta_seconds"), "error": r.get("error"),
            "push": r.get("push") or {},
        })
    h._send(200, {"enabled": bool(rt["cfg"].get("enabled")),
                  "count": len(out), "tasks": out})


@ROUTER.post("/admin/settings")
def _eg_image_settings_post(h, ctx):
    """热更新: 控制面板保存配置后立即刷新内存配置。
    reload_config=true 时重载磁盘配置(组/成员/密钥), 密钥仍走 ENC 密文实时解密。
    """
    global CFG
    body = h._read_body() or {}
    reloaded = False
    if body.get("reload_config"):
        try:
            CFG = gw_core.load_config(CONFIG_PATH)
            EG.bootstrap_port("image", CFG)
            _async_reset()          # async_callback 段可能被改过, 重建 cfg (已落盘任务不丢)
            reloaded = True
        except Exception as e:
            h._send(500, {"ok": False, "component": "image",
                          "error": "reload failed: %s" % e})
            return
    updated = []
    for it in (body.get("retry_configs") or []):
        if not isinstance(it, dict) or not it.get("group"):
            continue
        try:
            update_retry_config_for_group(
                it["group"], bool(it.get("enabled")),
                it.get("budget_sec"), it.get("max_retries"), it.get("interval"))
            updated.append(it["group"])
        except Exception:
            continue
    h._send(200, {"ok": True, "component": "image",
                  "updated": updated, "reloaded": reloaded})


@ROUTER.post("/admin/cache")
def _eg_image_cache_post(h, ctx):
    body = h._read_body()
    action = (body or {}).get("action", "clear")
    cache = EG.get_cache("image")
    if action == "clear":
        cache.clear()
        h._send(200, {"ok": True, "action": "clear", "stats": cache.stats()})
    else:
        h._send(200, cache.stats())


# ---------------------------------------------------------------- GET
@ROUTER.get("/healthz", "/health", exact=True)
def _eg_image_health(h, ctx):
    h._send(200, EG.health_payload("image", ROUTER, {
        "service": "enhanced-image-gateway",
        "uptime_sec": int(time.time()) - START_TS,
    }))


@ROUTER.get("/v1/models", exact=True)
def _eg_image_models(h, ctx):
    h._send(200, models_payload())


@ROUTER.get("/status", exact=True)
def _eg_image_status(h, ctx):
    h._send(200, status_payload())


@ROUTER.get("/activity", exact=True)
def _eg_image_activity(h, ctx):
    h._send(200, ACT.snapshot() if ACT is not None else
            {"service": "enhanced-image-gateway", "running": [],
             "recent": [], "counters": {}})


@ROUTER.get("/admin/cache", exact=True)
def _eg_image_cache_get(h, ctx):
    h._send(200, EG.get_cache("image").stats())


@ROUTER.get("/admin/routes", exact=True)
def _eg_image_routes(h, ctx):
    h._send(200, {"service": "enhanced-image-gateway", "routes": ROUTER.table()})


@ROUTER.get("/admin/enhanced", exact=True)
def _eg_image_enhanced(h, ctx):
    h._send(200, {
        "core_version": EG.__version__,
        "ports": EG.cfg().resolve_all_ports(),
        "cache": EG.get_cache("image").stats(),
        "events": EG.BUS.counters(),
        "recent_events": EG.BUS.history(30),
        "route_audit": EG.cfg().route_audit_cfg(),
        "recent_route_changes": EG_ROUTE.recent(20),
    })


@ROUTER.get("/files/*")
def _eg_image_files(h, ctx):
    path = urllib.parse.urlparse(ctx["path"]).path
    fname = os.path.basename(path[len("/files/"):])
    output_dir = CFG.get("output_dir") or gw_core.path_of("outputs", "images")
    output_dir = os.path.abspath(output_dir)
    fpath = os.path.join(output_dir, fname)
    if os.path.isfile(fpath):
        ext = os.path.splitext(fname)[1].lower()
        ctype = {".png": "image/png", ".jpg": "image/jpeg",
                 ".jpeg": "image/jpeg", ".webp": "image/webp",
                 ".gif": "image/gif"}.get(ext, "application/octet-stream")
        with open(fpath, "rb") as f:
            h._send_bytes(200, f.read(), ctype)
    else:
        h._send(404, {"error": {"message": "文件不存在"}})


@ROUTER.get("/", exact=True)
def _eg_image_root(h, ctx):
    h._send(200, {
        "service": "enhanced-image-gateway",
        "endpoints": ["GET /healthz", "GET /v1/models", "GET /status",
                      "GET /activity", "POST /v1/images/generations",
                      "GET /files/<name>", "GET /admin/routes",
                      "GET /admin/cache", "GET /admin/enhanced"],
    })


if __name__ == "__main__":
    main()
