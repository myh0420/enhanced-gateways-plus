#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
video-gateway - 视频生成本地网关 (默认 127.0.0.1:8799)
=====================================================
仿 free-llm-gateway 架构, 但只做「文生视频 / 图生视频」一件事。

与图片网关 (image-gateway.py) 完全分离: 独立进程、独立端口、独立配置、
独立日志与统计 —— 视频耗时长且上游易排队, 分开跑互不拖累。

视频天生是异步任务, 因此端点设计:
  POST /v1/videos           提交任务 -> 立即返回 {id, status:"queued"}
  GET  /v1/videos/{id}      查询任务状态与结果
  POST /v1/videos?wait=600  同步阻塞等待 (内部轮询直到完成/超时)

对外保持 OpenAI 兼容语义 (Sora 风格), 内部自动:
  - 池化多个上游组 (组 -> 模型成员 -> 凭证池)
  - 429 / 5xx / 队列满(503 video_queue_full) / 网络错 -> 冷却 key -> 切下一个重放
  - 上游返回 video_id 时后台轮询直到完成
  - 完成后自动下载落盘到 outputs/videos/

零第三方依赖: 纯标准库。
"""

import json
import logging
import os
import sys
import re
import time
import uuid
import threading
from concurrent.futures import ThreadPoolExecutor
import datetime
import urllib.parse
import base64
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import socket
import hashlib

# ---- 公共模块 (gateways/shared): gw_core / novai_quota ----
_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED_DIR = os.path.abspath(os.path.join(_HERE, "..", "shared"))
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

import gw_core
import imgshrink as IMGSHRINK     # 首尾帧/参考图压缩 (与图片网关共用 shared/imgshrink.py)
import async_push as AP           # 异步回调出口 (与图片网关共用 shared/async_push.py)
import host_guard                 # 主备域名守卫 (agnes 主域名被阻断时自动切备用)
gw_core.set_base_dir(_HERE)          # 配置/输出/日志都落在本网关目录

# ---- NovAI 跨网关每日免费额度 (视频单独 5/天) ----
_NOVAI_DIR = _SHARED_DIR
import novai_quota as NOVAI

# ---- 一致性三件套 + 长视频编排 (从 ai-drama-pipeline 借鉴, 最小侵入) ----
import video_consistency
import video_long

# ---- 活动追踪: 供控制面板实时查看「正在处理的视频任务 + 每一步」----
try:
    import activity as _activity_mod
    ACT = _activity_mod.ActivityLog(service="video")
except Exception:                      # 追踪失败绝不能影响网关本体
    _activity_mod = None
    ACT = None

if ACT is not None:
    try:
        gw_core.bind_activity(ACT)
    except Exception:
        pass

# ---- Enhanced Gateways 分层骨架 (../core): 端口 / 路由注册表 / 事件 ----
_EG_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
if not os.path.isdir(os.path.join(_EG_ROOT, "core")):
    _EG_ROOT = os.getcwd()
if _EG_ROOT not in sys.path:
    sys.path.insert(0, _EG_ROOT)
import core as EG
from core import routing as EG_ROUTE
from core.router import Router

CFG = {}
LOG = None
CD = gw_core.Cooldown()

# 临时性失败类别: 上游只是「现在忙」, 冷却后应自动恢复, 不算不可用
TRANSIENT_KINDS = ("queue_full", "cooldown", "rate_limited", "server_error")

# ---------------------------------------------------------------- 请求内等待重试 (默认关, 零副作用)
_RETRY_CFGS = {}          # group name -> {enabled/budget_sec/max_retries/interval}
_RETRY_LOCK = threading.Lock()


def _cfg_group_retry(gname):
    """从磁盘 CFG["groups"] 列表里找指定组的 retry 段 (组级配置真实位置)。"""
    for g in CFG.get("groups") or []:
        if isinstance(g, dict) and g.get("name") == gname:
            return g.get("retry") or {}
    return {}


def _retry_cfg(gname):
    """取某组的内部重试配置; 无则返回 None (退回原行为)。

    优先级: 面板热更新(_RETRY_CFGS) > 磁盘 CFG。
    面板下发的每项都是 base+group 合并后的最终值;
    {"enabled": False} 哨兵表示显式关闭, 阻止回落到磁盘 CFG。
    """
    with _RETRY_LOCK:
        hot = dict(_RETRY_CFGS[gname]) if gname in _RETRY_CFGS else None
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
        "budget_sec": int(override.get("budget_sec") or base.get("budget_sec") or 300),
        "max_retries": int(override.get("max_retries") or base.get("max_retries") or 2),
        "interval": float(override.get("interval") or base.get("interval") or 15),
    }


def update_retry_config_for_group(group_name, enabled, budget_sec, max_retries, interval):
    """被 /admin/settings 调用, 更新内存中的内部重试配置 (运行时立即生效)。"""
    with _RETRY_LOCK:
        if enabled:
            _RETRY_CFGS[group_name] = {
                "enabled": True,
                "budget_sec": int(budget_sec or 300),
                "max_retries": int(max_retries or 2),
                "interval": float(interval or 15),
            }
        else:
            _RETRY_CFGS[group_name] = {"enabled": False}   # 哨兵: 显式关闭


KEY_STATS = None
START_TS = int(time.time())
CONFIG_PATH = gw_core.path_of("video-config.json")
PID_PATH = gw_core.path_of("video-gateway.pid")

TASKS = {}
TASKS_LOCK = threading.Lock()

# ---- 平滑停机 / 停机补偿 (2026-12-08) -------------------------------------
# 面板里点"停止"原来直接 taskkill /f: 正在下载的成片当场被杀, 任务停在 processing。
# 现在 POST /admin/shutdown 先置位 STOP_EVENT: 不再领新任务, 等在飞的最多 drain 秒,
# 再自己退出; 面板优先走这条路, 失败才硬杀。
STOP_EVENT = threading.Event()
_INFLIGHT = set()                     # 正在轮询/下载的任务 id
_INFLIGHT_LOCK = threading.Lock()
_SRV = {"srv": None, "draining": False}


def _hb_path():
    return gw_core.path_of("video-heartbeat.json")


def _write_json_atomic(path, obj):
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False)
    os.replace(tmp, path)


def _hb_tick(status="running"):
    """心跳文件: 重启后靠它算"这段停机多长时间", 停机时间不计入任务超时。
    (只写不读, 崩了/被硬杀也能留下最后一个时间点)"""
    try:
        _write_json_atomic(_hb_path(), {
            "pid": os.getpid(), "ts": int(time.time()), "status": status,
        })
    except Exception:
        pass


def _take_downtime():
    """读心跳算出停止时长(秒); 没有心跳或不足 60s 视为 0。"""
    try:
        with open(_hb_path(), "r", encoding="utf-8") as f:
            hb = json.load(f) or {}
        ts = int(hb.get("ts") or 0)
    except Exception:
        return 0
    if ts <= 0:
        return 0
    down = int(time.time()) - ts
    return down if down >= 60 else 0


def _cleanup_partials():
    """清掉上次被杀留下的半截下载文件 (*.mp4.part)。"""
    try:
        output_dir = CFG.get("output_dir") or gw_core.path_of("outputs", "videos")
        n = 0
        for fn in os.listdir(output_dir):
            if fn.endswith(".part"):
                try:
                    os.remove(os.path.join(output_dir, fn))
                    n += 1
                except Exception:
                    pass
        if n:
            log("清理残留临时文件: %d 个 .part", n)
    except Exception:
        pass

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
            mc = mc_raw if mc_raw >= 1 else min(members_count, 6) if members_count > 0 else 1
            _GROUP_LOCKS[gname] = threading.Semaphore(mc) if mc > 1 else threading.Lock()
        return _GROUP_LOCKS[gname]


# 向后兼容旧名
_group_lock = _group_sem


def _log_fmt(msg, a):
    """把 (msg, args) 先安全格式化; 不匹配则返回 None, 由调用方降级。
    自己格式化 (而不是交给 logging) 有两个好处: ①格式串写错永远不会变成异常
    ②不会在 stderr 上刷 "--- Logging error ---" 噪音。"""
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
            # 格式串和参数不匹配: 原样回退, 绝不影响请求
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


# ---------------------------------------------------------------- 参考素材上限
# 各家视频模型对「参考素材数量」有硬上限, 超了不是截断而是整请求 400:
#   agnes /v1/videos: images cannot contain more than 5 items (max_images=5)
# 后果很贵: 5 把 key 各打一次 400, 一次任务白等 1~3 分钟, 面板上还显示成"失败"。
# 所以按「模型」配上限, 在网关侧按调用方给的顺序截断(前 N 项保留 = 调用方优先级),
# 并且**留痕**: 日志 WARNING + 任务 JSON 的 params._eg_ref_capped, 不静默换答案。
_REF_KINDS = ("images", "videos", "audios")


def _reference_limits(member):
    """参考素材上限: 顶层 -> 组 -> 成员, 后者覆盖前者; 0/缺失=不限。

    配置形态 (三个层级都支持, 键名一致):
        "reference_limits": {"images": 5, "videos": 0, "audios": 0}
    显式写 0 表示该层明确"不限", 用来覆盖上层的限制。
    """
    member = member or {}
    lim = {k: 0 for k in _REF_KINDS}
    layers = [
        CFG.get("reference_limits"),
        (member.get("_group") or {}).get("reference_limits"),
        member.get("reference_limits"),
    ]
    for src in layers:
        if not isinstance(src, dict):
            continue
        for k in _REF_KINDS:
            if k not in src or src.get(k) is None:
                continue
            try:
                v = int(src[k])
            except (TypeError, ValueError):
                continue
            if v >= 0:
                lim[k] = v
    return lim


def _strip_internal(fwd):
    """剥掉网关内部键(下划线前缀), 绝不发往上游。"""
    return {k: v for k, v in (fwd or {}).items() if not str(k).startswith("_")}


# ------------------------------------------------------- 参考上限: 撞错学习(落库)
# 为什么不是"同步时拿": 上游 /models 根本不返回容量字段。2026-12-17 实测 agnes
# 两个站 (apihub.agnes-ai.cn / api.agnes-ai.cn) 的 /v1/models 只有
#   id / object / created / owned_by / supported_endpoint_types
# 没有参考数量、没有 max_seconds、没有像素。OpenAI 的 /models 规范里也没有这些。
# 所以"能拿到就填"在标准端点上永远拿不到, 等于没做。
#
# 真正权威且必然出现的信号是 400 错误体 —— 上游自己把数字写出来了:
#   {"code":"invalid_request","message":"images cannot contain more than 5 items",
#    "data":{"max_images":5,"param":"images"}}
# 于是照 shared/out_budget.py 学 out_max 的套路: 撞上一次就记住, 下次提前截断。
#
# 优先级: 手工 reference_limits(三层) > 学到值 > 不限(0)。手工值永不被学到值覆盖。
# 学到值带 TTL(默认 30 天): 上游哪天放宽, 不会永久卡着旧上限。
LEARNED_PATH = os.path.join(_EG_ROOT, "enh_state", "ref_limits_learned.json")
_LEARNED_TTL_DEFAULT = 30          # 天; 配置 reference_limits_learned_ttl_days 可改
_learned_lock = threading.Lock()
_learned_cache = {"sig": None, "data": {}}


def _learned_ttl_days():
    raw = CFG.get("reference_limits_learned_ttl_days")
    if raw is None:
        raw = _LEARNED_TTL_DEFAULT
    try:
        v = float(raw)
    except (TypeError, ValueError):
        v = float(_LEARNED_TTL_DEFAULT)
    return max(0.0, v)          # 0 = 不过期(显式 0 与"没配"要区分, 不能写成 or)


def _learned_key(group, model):
    return "%s|%s" % (group or "", model or "")


def _learned_load(refresh=False):
    """读学到值. 按 (路径, mtime) 缓存, 外部改了文件能自动跟上; TTL 过期的条目忽略。"""
    try:
        mtime = os.path.getmtime(LEARNED_PATH)
    except OSError:
        mtime = None
    sig = (mtime, _learned_ttl_days())
    if not refresh and _learned_cache["sig"] == sig:
        return _learned_cache["data"]
    entries = {}
    if mtime is not None:
        try:
            with open(LEARNED_PATH, "r", encoding="utf-8") as f:
                raw = json.load(f) or {}
            entries = raw.get("entries") or {}
            if not isinstance(entries, dict):
                entries = {}
        except Exception as e:
            logw("学到值读取失败, 按无学到值处理: %r", e)
            entries = {}
    ttl = _learned_ttl_days()
    now = time.time()
    alive, expired = {}, 0
    for k, ent in entries.items():
        lims = (ent or {}).get("limits") or {}
        keep = {}
        for kind, rec in lims.items():
            if kind not in _REF_KINDS or not isinstance(rec, dict):
                continue
            try:
                limit = int(rec.get("limit"))
            except (TypeError, ValueError):
                continue
            at = rec.get("at_ts")
            if ttl > 0 and isinstance(at, (int, float)) and (now - at) > ttl * 86400:
                expired += 1
                continue
            keep[kind] = rec
        if keep:
            alive[k] = {"limits": keep, "group": (ent or {}).get("group"),
                        "model": (ent or {}).get("model")}
    if expired:
        log("学到值: %d 条已过 TTL(%.0f 天)被忽略", expired, ttl)
    _learned_cache["sig"] = sig
    _learned_cache["data"] = alive
    return alive


def _learned_save(all_entries):
    """原子写回. 失败只告警, 绝不影响主流程。"""
    os.makedirs(os.path.dirname(LEARNED_PATH), exist_ok=True)
    tmp = LEARNED_PATH + ".tmp"
    doc = {"version": 1,
           "updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
           "_note": "参考素材上限的错误学习结果: 上游 400 里报的 max_images/max_videos/"
                    "max_audios。手工 reference_limits 优先于这里的值; 条目按 TTL 过期。"
                    "POST /admin/ref_limits/clear 可清空。",
           "entries": all_entries}
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False, indent=2)
    os.replace(tmp, LEARNED_PATH)
    _learned_cache["sig"] = None      # 下次读重新取 mtime


def _learned_clear(group="", model="", kind=""):
    """清学到值: 三个参数都可空, 空=该维度通配; 全空=清空。返回删除条数。"""
    group = (group or "").strip()
    model = (model or "").strip()
    kind = (kind or "").strip()
    removed = 0
    with _learned_lock:
        try:
            with open(LEARNED_PATH, "r", encoding="utf-8") as f:
                doc = json.load(f) or {}
        except Exception:
            doc = {}
        entries = doc.get("entries")
        if not isinstance(entries, dict):
            entries = {}
        if not (group or model or kind):
            removed = len(entries)
            entries = {}
        else:
            for k in list(entries.keys()):
                ent = entries.get(k) or {}
                if group and ent.get("group") != group:
                    continue
                if model and ent.get("model") != model:
                    continue
                if kind:
                    lims = ent.get("limits") or {}
                    if kind not in lims:
                        continue
                    lims.pop(kind, None)
                    removed += 1
                    if lims:
                        ent["limits"] = lims
                        entries[k] = ent
                    else:
                        entries.pop(k, None)
                    continue
                entries.pop(k, None)
                removed += 1
        _learned_save(entries)
    _learned_cache["sig"] = None
    if removed:
        log("清空学到参考上限: 删除 %d 条 (group=%s model=%s kind=%s)",
            removed, group or "*", model or "*", kind or "*")
    return removed


def _learned_limits(member):
    """某成员学到值: {kind: {limit, source, param, at, observed, at_ts}}"""
    g = (member.get("_group") or {}).get("name")
    m = member.get("model")
    ent = _learned_load().get(_learned_key(g, m)) or {}
    lims = ent.get("limits") or {}
    return {k: dict(v) for k, v in lims.items() if k in _REF_KINDS}


def _merged_limits(member):
    """生效上限 + 来源。返回 (limits{kind:int}, sources{kind:"manual"|"learned"|"none"})

    手工三层任一显式写过某类(含显式 0=不限) -> 该类以手工为准, 学到值不参与。
    """
    manual, explicit = {}, set()
    for src in (CFG.get("reference_limits"),
                (member.get("_group") or {}).get("reference_limits"),
                (member or {}).get("reference_limits")):
        if not isinstance(src, dict):
            continue
        for k in _REF_KINDS:
            if k not in src or src.get(k) is None:
                continue
            try:
                v = int(src[k])
            except (TypeError, ValueError):
                continue
            if v >= 0:
                manual[k] = v
                explicit.add(k)
    limits = {k: manual.get(k, 0) for k in _REF_KINDS}
    sources = {k: ("manual" if k in explicit else "none") for k in _REF_KINDS}
    for k, rec in _learned_limits(member).items():
        if k in explicit:
            continue
        limits[k] = int(rec.get("limit") or 0)
        sources[k] = "learned"
    return limits, sources


# 400 错误体 -> (字段名, 类别)。结构化字段最可靠; 拿不到再退回 message 正则。
_MAX_FIELDS = (("max_images", "images"), ("max_videos", "videos"),
               ("max_audios", "audios"), ("max_audio", "audios"))
_RE_MORE_THAN = re.compile(r"more than\s+(\d+)\s+item", re.I)
_RE_CN_LIMIT = re.compile(r"(?:images|videos|audios|图片|视频|音频)[^\d]{0,12}"
                          r"(?:cannot contain more than|不能超过|最多)\s*(\d+)", re.I)
_KIND_WORDS = (("images", "images"), ("image", "images"), ("图片", "images"),
               ("videos", "videos"), ("video", "videos"), ("视频", "videos"),
               ("audios", "audios"), ("audio", "audios"), ("音频", "audios"))


def _parse_ref_limit_error(body):
    """从 400 错误体里抽出「哪类素材、上限多少」。抽不到返回 None。"""
    if not body:
        return None
    try:
        obj = json.loads(body)
    except Exception:
        obj = None
    if isinstance(obj, dict):
        # 错误体可能嵌一层: {"error": {...}} / {"data": {...}}
        blobs = [obj, obj.get("data"), obj.get("error")]
        if isinstance(obj.get("error"), dict):
            blobs.append(obj["error"].get("data"))
        for b in blobs:
            if not isinstance(b, dict):
                continue
            for fld, kind in _MAX_FIELDS:
                if fld in b:
                    try:
                        n = int(b.get(fld))
                    except (TypeError, ValueError):
                        continue
                    if n >= 0:
                        param = str(b.get("param") or "")
                        return {"kind": kind, "limit": n, "field": fld,
                                "param": param,
                                "reason": str(b.get("message") or "")[:200]}
        # 结构化字段没有 -> 看 message
        msg = ""
        for b in blobs:
            if isinstance(b, dict) and b.get("message"):
                msg = str(b["message"])
                break
        if msg:
            m = _RE_MORE_THAN.search(msg)
            if m:
                low = msg.lower()
                for w, kind in _KIND_WORDS:
                    if w in low:
                        return {"kind": kind, "limit": int(m.group(1)),
                                "field": "message", "param": w,
                                "reason": msg[:200]}
    txt = body
    m = _RE_CN_LIMIT.search(txt)
    if m:
        low = txt.lower()[:m.start() + 20]
        for w, kind in _KIND_WORDS:
            if w in low:
                return {"kind": kind, "limit": int(m.group(1)),
                        "field": "regex", "param": w, "reason": txt[:200]}
    return None


def _learn_from_error(member, status, body, sent=None):
    """上游 4xx 明确报了某类素材上限 -> 落库, 下次自动截断。返回学到的 dict 或 None。"""
    if not (400 <= int(status or 0) < 500):
        return None
    got = _parse_ref_limit_error(body)
    if not got:
        return None
    g = (member.get("_group") or {}).get("name") or ""
    model = member.get("model") or ""
    key = _learned_key(g, model)
    now = time.time()
    sent_n = None
    if isinstance(sent, dict):
        for fld in ("images", "reference_images", "reference_videos",
                    "audios", "reference_audios"):
            v = sent.get(fld)
            if isinstance(v, list):
                sent_n = (sent_n or 0) + len(v)
    rec = {"limit": got["limit"], "source": "upstream_error",
           "at": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now)),
           "at_ts": now, "param": got.get("param") or "",
           "field": got.get("field") or "", "observed": sent_n,
           "reason": got.get("reason") or ""}
    try:
        with _learned_lock:
            try:
                with open(LEARNED_PATH, "r", encoding="utf-8") as f:
                    doc = json.load(f) or {}
            except Exception:
                doc = {}
            entries = doc.get("entries")
            if not isinstance(entries, dict):
                entries = {}
            ent = entries.get(key)
            if not isinstance(ent, dict):
                ent = {"group": g, "model": model, "limits": {}}
            lims = ent.get("limits")
            if not isinstance(lims, dict):
                lims = {}
            old = (lims.get(got["kind"]) or {}).get("limit")
            lims[got["kind"]] = rec
            ent["limits"] = lims
            ent["group"], ent["model"] = g, model
            entries[key] = ent
            _learned_save(entries)
    except Exception as e:
        logw("学到参考上限落库失败(不影响本次请求): %r", e)
        return None
    if old == got["limit"]:
        log("%s::%s 参考上限 %s=%d 再次确认(上游 %s 400)", g, model,
            got["kind"], got["limit"], status)
    else:
        logw("%s::%s 学到参考上限 %s=%d (上游 %s, %s=%s, 本次发出 %s) —— "
             "已落库 %s, 后续请求按此截断",
             g, model, got["kind"], got["limit"], status,
             got.get("field"), got["limit"],
             sent_n if sent_n is not None else "-",
             os.path.basename(LEARNED_PATH))
    _learned_cache["sig"] = None
    return got


def _cap_reference_arrays(out, member):
    """把参考素材数组截到模型上限, 前 N 项保留(顺序即调用方优先级)。"""
    lim, srcs = _merged_limits(member)
    capped = {}
    # 数组字段 -> 上限类别。reference_images 与 images 同属"图片"预算。
    for key, kind in (("images", "images"),
                      ("reference_images", "images"),
                      ("reference_videos", "videos"),
                      ("audios", "audios"),
                      ("reference_audios", "audios")):
        cap = lim.get(kind) or 0
        arr = out.get(key)
        if not cap or not isinstance(arr, list) or len(arr) <= cap:
            continue
        dropped = len(arr) - cap
        out[key] = arr[:cap]
        capped[key] = {"kept": cap, "dropped": dropped, "limit": cap,
                       "source": srcs.get(kind) or "none"}
        logw("%s 超出模型参考上限(%d, 来源=%s): %d -> %d, 丢弃 %d 项(保留前 %d 项)",
             key, cap, srcs.get(kind) or "none", len(arr), cap, dropped, cap)
    if capped:
        # 下划线前缀: 只做内部留痕, 发上游前由 _strip_internal 剥掉
        out["_eg_ref_capped"] = capped
    return out


# ---------------------------------------------------------------- 参考图预处理
# 首尾帧 / 参考图如果以 base64 直接进请求体, 大图同样会把 body 撑爆 (agnes 1MB 级断连)。
# 这里只压 data URI 与裸 base64; http(s) URL 由上游自己下载, body 很小, 不动。
def _shrink_ref_images(out):
    lim = IMGSHRINK.resolve_limits(CFG)
    if not lim.get("compress", True):
        return out
    for k in ("image", "image_url", "first_frame", "last_frame"):
        v = out.get(k)
        if isinstance(v, str) and v.strip():
            nv = IMGSHRINK.maybe_shrink_value(v, lim, True, log, logw, where=k)
            if nv is not v:
                out[k] = nv
    for key in ("reference_images", "images"):
        v = out.get(key)
        if isinstance(v, list):
            out[key] = [
                IMGSHRINK.maybe_shrink_value(x, lim, True, log, logw,
                                             where="%s[%d]" % (key, i))
                if isinstance(x, str) else x
                for i, x in enumerate(v)]
    return out


# ---------------------------------------------------------------- 候选构建
def build_candidates(model_filter=None):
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
        return (int(m.get("order", 99)), m.get("_key_id", ""), m.get("model", ""))

    cands.sort(key=sort_key)
    return cands


# ---------------------------------------------------------------- 参数归一化
def normalize_video_params(payload, member):
    """把 OpenAI 风格参数归一成上游 Agnes 契约。"""
    p = dict(payload or {})
    out = {}

    out["model"] = member["model"]
    out["prompt"] = p.get("prompt", "")

    # 时长: 支持 seconds / duration, 夹到 [4,12]
    secs = p.get("seconds", p.get("duration", CFG.get("default_seconds", 5)))
    try:
        secs = int(secs)
    except Exception:
        secs = 5
    out["seconds"] = str(max(4, min(12, secs)))

    # 分辨率: size 可能是 "720P"/"1080P"/"1K"/"2K" 或 "1280x720"
    res = str(p.get("size") or p.get("resolution") or
              CFG.get("default_resolution", "720P")).upper()
    m = re.match(r"^(\d{3,4})\s*[xX*]\s*(\d{3,4})$", res)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        out["size"] = "720P"  # 像素尺寸交给 aspect_ratio 表达
        out["_size_pixel"] = f"{w}x{h}"
        if w == h:
            out["aspect_ratio"] = "1:1"
        elif w > h:
            out["aspect_ratio"] = "16:9"
        else:
            out["aspect_ratio"] = "9:16"
    else:
        valid = {"720P", "1080P", "1K", "2K"}
        out["size"] = res if res in valid else "720P"
        out["_size_pixel"] = {
                "720P": "1280x720", "1080P": "1920x1080",
                "1K": "1920x1080", "2K": "1920x1080",
            }.get(out["size"], "1280x720")
        out["aspect_ratio"] = p.get("aspect_ratio", CFG.get("default_aspect_ratio", "16:9"))

    # 图像字段统一收集: 显式 mode 与「由 image 推断 mode」两条分支都要用。
    # 以前只写在推断分支里, 调用方显式传 mode=keyframe + image 时图片会被丢,
    # 上游改报 "keyframe mode requires first_frame and/or last_frame"。
    # 收进来后由下面的「模式互斥保护」按 mode 决定保留还是剥掉:
    #   keyframe 保留、reference/text 剥掉。
    for _k in ("image", "image_url"):
        if p.get(_k):
            out[_k] = p[_k]

    # agnes 的多图参考字段是 images（数组）；reference_images 是网关内部的一致性字段，
    # 直接透给 agnes 会 400 "not an allowed request field"。调用方（shuohao ⑨）显式传
    # images 时原样收下，由下面的「模式互斥保护」按 mode 决定保留还是剥掉。
    if isinstance(p.get("images"), list) and p["images"]:
        out["images"] = list(p["images"])

    # 模式推断 (agnes 契约对齐):
    #   - 显式 mode 优先;
    #   - reference_images(多图参考) -> reference;
    #   - 单图(image/image_url) 或 首尾帧(first_frame/last_frame) -> keyframe;
    #   - 其余 -> text.
    # 注意: agnes 把「单图 / 首尾帧」都归入 keyframe, 只有「多张参考图」才用 reference
    # (images 数组). 网关据此推断, 与 agnes 一致. 其它厂商(zhipu/novai/comfyui)在
    # request_overrides 里 drop 了 mode, 改这里不影响它们.
    if p.get("mode"):
        # agnes 只接受 text/keyframe/reference; 调用方常传别名(t2v/text-to-video 等),
        # 原样透传会被上游 400 invalid mode。此处归一到白名单, 图相关别名映射到 keyframe。
        _raw_mode = str(p["mode"]).strip().lower().replace("_", "-").replace(" ", "")
        _KEYFRAME_ALIASES = {"keyframe", "image", "image2video", "image-to-video",
                             "i2v", "img2video", "first-frame", "last-frame",
                             "firstframe", "lastframe", "frame"}
        _REFERENCE_ALIASES = {"reference", "references", "ref", "multi-image",
                              "multiimage", "image-reference"}
        _TEXT_ALIASES = {"text", "txt", "t2v", "text2video", "text-to-video",
                         "text-to-video", "text2vid"}
        if _raw_mode in _KEYFRAME_ALIASES:
            out["mode"] = "keyframe"
        elif _raw_mode in _REFERENCE_ALIASES:
            out["mode"] = "reference"
        elif _raw_mode in _TEXT_ALIASES:
            out["mode"] = "text"
        else:
            out["mode"] = "text"  # 未知值兜底为 text, 绝不把非法值透传给上游
    elif p.get("images") or p.get("reference_images"):
        out["mode"] = "reference"
    elif p.get("image") or p.get("image_url") or p.get("first_frame") or p.get("last_frame"):
        # 图字段已由上面的统一收集 + 下面的透传白名单收好, 这里只定模式。
        out["mode"] = "keyframe"
    else:
        out["mode"] = "text"

    # 透传其它可选参数（含图生视频 / 首尾帧生视频字段）
    for k in ("negative_prompt", "seed", "prompt_extend", "watermark", "audio",
              "first_frame", "last_frame"):
        if p.get(k) is not None:
            out[k] = p[k]

    # 一致性三件套 (reference_images / style_prefix / reference_videos)
    video_consistency.augment(out, payload, member)

    for k, v in (member.get("_group", {}).get("default_params") or {}).items():
        out.setdefault(k, v)

    # 组级/一致性注入的 reference_images 也应触发 reference 模式 (当调用方未显式指定 mode 时)
    _mode = str(out.get("mode", "text")).lower()
    if "mode" not in (payload or {}) and (out.get("reference_images") or out.get("images")) \
            and _mode == "text":
        _mode = "reference"
        out["mode"] = "reference"

    # 模式互斥保护: 调用方误传交叉字段时统一清理, 避免上游返回 400.
    #   - reference(多图参考): 剥掉单图与首尾帧字段, 保留 reference_images/reference_videos;
    #   - keyframe(单图 / 首尾帧): 保留 image/first_frame/last_frame, 剥掉多图参考系;
    #   - text: 全部剥掉.
    if _mode == "reference":
        out.pop("first_frame", None)
        out.pop("last_frame", None)
        out.pop("image", None)
        out.pop("image_url", None)
    elif _mode == "keyframe":
        out.pop("reference_images", None)
        out.pop("reference_videos", None)
        out.pop("images", None)
    else:  # text
        for _k in ("first_frame", "last_frame", "image", "image_url",
                   "reference_images", "reference_videos", "images"):
            out.pop(_k, None)

    # 成员级参数覆写 —— 把各家契约差异留在配置里 (如智谱视频要 quality/with_audio/fps,
    # 而不是 Agnes 的 mode/seconds 字符串), 代码保持厂商无关.
    # negative_prompt 智能路由: 不支持负向的源 (如 agnes video text queue) 会自动拼入正向 prompt,
    # 避免 400 invalid_request 误伤整组冷却.
    out = gw_core.apply_request_overrides(out, member)

    # 关键帧模式的画幅由输入图决定，上游（Agnes）明确拒绝显式 aspect_ratio：
    #   "keyframe mode cannot set aspect_ratio; output follows the input image"
    # 归一化前面无条件补了 aspect_ratio（size 像素推导 / 默认 16:9），这里按模式剥掉。
    # 放在 request_overrides 之后，连配置里 set 进来的也会被清掉；作为兜底避免 400。
    # 只对各厂商自己声明的组生效，其他组（text 模式或允许该参数的厂商）行为不变。
    if _mode == "keyframe" and bool(
            member.get("keyframe_drop_aspect_ratio")
            or (member.get("_group") or {}).get("keyframe_drop_aspect_ratio")):
        out.pop("aspect_ratio", None)

    out = gw_core.prepare_neg_for_member(out, member.get("_group"), member)
    # 参考素材数量上限: 必须在 _shrink_ref_images 之前 —— 已经要丢的图不必先压缩。
    out = _cap_reference_arrays(out, member)
    # 最后一步: 把首尾帧/参考图里超标的 base64 压进上限 (URL 不动)
    out = _shrink_ref_images(out)
    return out


# ---------------------------------------------------------------- 任务管理
# 任务落盘 (2026-12-06): 此前 TASKS 是纯内存 dict, 进程一重启, 已提交的上游任务
# 就彻底失联 —— 调用方 GET /v1/videos/<id> 得到 404, 上游那边还在跑并且照样计费。
# 现在每个任务写一个 <id>.json, 启动时回读, 进程内的轮询线程接着推进。
TASK_DIR = os.path.join(_EG_ROOT, "enh_state", "video-tasks")


def _task_keep_hours():
    try:
        return max(1.0, float(CFG.get("task_keep_hours") or 168))
    except Exception:
        return 168.0


def _task_path(tid):
    return os.path.join(TASK_DIR, "%s.json" % tid)


def _persist_task(task):
    """原子写单个任务文件。失败只记日志, 绝不影响请求主流程。"""
    if not task or not task.get("id"):
        return False
    try:
        os.makedirs(TASK_DIR, exist_ok=True)
        p = _task_path(task["id"])
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(task, f, ensure_ascii=False)
        os.replace(tmp, p)
        return True
    except Exception as e:
        log("任务落盘失败 %s: %s", task.get("id"), e)
        return False


def _load_tasks():
    """启动时把磁盘上的任务读回 TASKS(含已完成的, 保证重启后 GET 仍能查到结果)。"""
    loaded = 0
    if not os.path.isdir(TASK_DIR):
        return 0
    cutoff = time.time() - _task_keep_hours() * 3600
    try:
        names = os.listdir(TASK_DIR)
    except Exception:
        return 0
    with TASKS_LOCK:
        for fn in names:
            if not fn.endswith(".json"):
                continue
            p = os.path.join(TASK_DIR, fn)
            try:
                with open(p, "r", encoding="utf-8") as f:
                    t = json.load(f)
                if not isinstance(t, dict) or not t.get("id"):
                    continue
                if float(t.get("created_at") or 0) < cutoff:
                    os.remove(p)
                    continue
                TASKS[t["id"]] = t
                loaded += 1
            except Exception as e:
                log("任务回读失败 %s: %s", fn, e)
    if loaded and LOG:
        LOG.info("restored %d video task(s) from %s", loaded, TASK_DIR)
    return loaded


def _prune_tasks():
    """清掉超过保留期的终态任务(内存 + 磁盘)。在途任务永不清理。"""
    cutoff = time.time() - _task_keep_hours() * 3600
    dead = []
    with TASKS_LOCK:
        for tid, t in list(TASKS.items()):
            if t.get("status") in ("completed", "failed") \
                    and float(t.get("updated_at") or t.get("created_at") or 0) < cutoff:
                dead.append(tid)
                TASKS.pop(tid, None)
    for tid in dead:
        try:
            os.remove(_task_path(tid))
        except Exception:
            pass
    return len(dead)


_TASK_TIMEOUT_MIN = 60
_TASK_TIMEOUT_MAX = 86400


def _task_timeout_override(payload):
    """调用方可按请求指定「这个任务我愿意等多久」(秒)。

    视频的合法等待跨度很大: 4 秒短片两分钟就出, 12 秒片在免费池里可能拖十几分钟,
    不同调用方的耐心也完全不同。与其让所有人共用一个全局上限、要么太短误杀、
    要么太长留着僵尸, 不如让更清楚自己预算的调用方说话; 不给就用 task_max_wait_sec。
    """
    for k in ("max_wait_sec", "task_timeout_sec"):
        v = (payload or {}).get(k)
        if v in (None, "", False):
            continue
        try:
            n = int(float(v))
        except (TypeError, ValueError):
            continue
        if n <= 0:
            continue
        return max(_TASK_TIMEOUT_MIN, min(_TASK_TIMEOUT_MAX, n))
    return None


def _new_task(payload, member):
    tid = "vt_" + uuid.uuid4().hex[:16]
    now = int(time.time())
    task = {
        "id": tid,
        "object": "video",
        "status": "queued",
        "model": member["model"],
        # 调用方点名的模型 (与 model 不同即说明发生了一次 fallback)
        "requested_model": (payload or {}).get("model") or None,
        "abbr": gw_core.model_abbr(member),
        "group": member["_group"].get("name"),
        "key_id": member.get("_key_id"),
        "prompt": (payload or {}).get("prompt", ""),
        "params": normalize_video_params(payload, member),
        "upstream_task_id": None,
        "upstream_url": None,
        "url": None,
        "local_path": None,
        "file": None,
        "local_url": None,
        "progress": 0,
        "created_at": now,
        "updated_at": now,
        "completed_at": None,
        # 本任务的等待上限 (None = 用 task_max_wait_sec)
        "timeout_sec": _task_timeout_override(payload),
        "error": None,
        "attempts": [],
    }
    with TASKS_LOCK:
        TASKS[tid] = task
    _persist_task(task)
    return task


def _update_task(tid, **kw):
    with TASKS_LOCK:
        t = TASKS.get(tid)
        if not t:
            return None
        t.update(kw)
        t["updated_at"] = int(time.time())
        snap = dict(t)
    _persist_task(snap)
    return snap


# ---------------------------------------------------------------- 提交幂等
# 调用方用 task_id 作为幂等键: 同步等待超时后重试 POST 不能重复提交上游（会重复扣费）。
# 这里只记「client task_id -> 网关任务 id + 参数指纹」，与 TASKS 解耦，带 TTL 与上限。
CLIENT_INDEX = {}
CLIENT_INDEX_LOCK = threading.Lock()
CLIENT_INDEX_TTL = 86400        # 24h，与回调记录 TTL 对齐（可被配置覆盖）
CLIENT_INDEX_MAX = 5000


def _client_ttl():
    try:
        h = float(CFG.get("idempotency_ttl_hours") or 24)
    except Exception:
        h = 24.0
    return max(60.0, h * 3600.0)


def _payload_sig(payload):
    """请求参数指纹。排除控制字段与投递预算 —— 重试时改 wait 不应判成"参数不同"。"""
    skip = set(AP.VIDEO_CALLBACK_FIELDS) | {"wait", "delivery",
                                           "max_wait_sec", "task_timeout_sec"}
    keep = {k: v for k, v in (payload or {}).items() if k not in skip}
    try:
        raw = json.dumps(keep, sort_keys=True, ensure_ascii=False, default=str)
    except Exception:
        raw = str(sorted(keep.items()))
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()


def _client_get(cid):
    now = time.time()
    with CLIENT_INDEX_LOCK:
        rec = CLIENT_INDEX.get(cid)
        if not rec:
            return None
        if now - rec.get("ts", 0) > _client_ttl():
            CLIENT_INDEX.pop(cid, None)
            return None
        return dict(rec)


def _client_remember(cid, tid, sig):
    now = time.time()
    with CLIENT_INDEX_LOCK:
        if len(CLIENT_INDEX) >= CLIENT_INDEX_MAX:
            for k, v in list(CLIENT_INDEX.items()):
                if now - v.get("ts", 0) > _client_ttl():
                    CLIENT_INDEX.pop(k, None)
            while len(CLIENT_INDEX) >= CLIENT_INDEX_MAX:
                oldest = min(CLIENT_INDEX, key=lambda k: CLIENT_INDEX[k].get("ts", 0))
                CLIENT_INDEX.pop(oldest, None)
        CLIENT_INDEX[cid] = {"task_id": tid, "sig": sig, "ts": now}


def _delivery_view(resp, task, cb, delivery, budget=0):
    """给 202 响应补「怎么拿结果」的说明（不改原有字段，只加）。"""
    t = dict(task or {})
    out = dict(resp or {}) if isinstance(resp, dict) else {}
    tid = t.get("id") or out.get("id")
    cid = (cb or {}).get("task_id") or t.get("client_task_id") or tid
    out["id"] = tid
    out["task_id"] = cid
    out["object"] = "video"
    out["status"] = t.get("status") or out.get("status") or "queued"
    out["model"] = t.get("model") or out.get("model")
    out["progress"] = t.get("progress", out.get("progress"))
    out["poll_url"] = "/v1/videos/%s" % tid
    out["task_url"] = "/v1/tasks/%s" % cid
    out["delivery"] = delivery
    if budget:
        out["eta_seconds"] = budget
    inline = bool(AP.load_cfg(CFG).get("inline_video"))
    out["callback"] = ({"mode": "once", "inline": inline,
                        "url": (cb or {}).get("url")} if (cb or {}).get("url") else None)
    out.pop("client_task_id", None)
    # callback.token 只存内存里给推送用，绝不回给客户端
    out.pop("callback_token", None)
    return out


def get_task(tid):
    with TASKS_LOCK:
        t = TASKS.get(tid)
        if t:
            return dict(t)
    # 内存里没有: 可能是重启后内存刚清空、还没跑 _load_tasks, 或任务文件比进程新。
    # 直接读盘兜底, 避免"任务其实在上游跑着, 网关却回 404"。
    p = _task_path(str(tid or ""))
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            t = json.load(f)
        if isinstance(t, dict) and t.get("id"):
            with TASKS_LOCK:
                TASKS.setdefault(t["id"], t)
            return dict(t)
    except Exception as e:
        log("任务读盘失败 %s: %s", tid, e)
    return None


# ============================================================================
# 异步回调出口 (2026-11-25) —— 视频侧**只留出口, 默认不启用**
#   现状: 调用方（shuohao）用 POST /v1/videos 拿 id, 再 GET /v1/videos/<id> 轮询,
#         这条路完全不动。这里只是把「回调」的挂点提前留好:
#           POST /v1/videos 接受 task_id / sync_callback_url / sync_callback_token,
#           任务进入终态（completed / failed）时, 若 video-config.json 的
#           async_callback.enabled=true, 才落库并主动 POST 一次结果。
#   默认 enabled=false -> 收字段、存字段、绝不推送, 行为与改动前逐字节一致。
#   端口: 回调 body 的 video 段默认只放元数据（file / local_path / bytes / sha256）,
#         inline_video=true 且体积允许时才内嵌 base64。
# ============================================================================
_ASYNC = None


def _async_log(fmt, *a):
    if LOG:
        try:
            LOG.info(fmt, *a)
        except Exception:
            pass


def _async_rt():
    global _ASYNC
    if _ASYNC:
        return _ASYNC
    cfg = AP.load_cfg(CFG)
    base = os.path.join(_EG_ROOT, "enh_state")
    store = AP.TaskStore(os.path.join(base, "async-tasks", "video"),
                         cfg.get("poll_ttl_hours") or 24)
    pusher = AP.Pusher(store, cfg, log=_async_log)
    _ASYNC = {"cfg": cfg, "store": store, "pusher": pusher}
    return _ASYNC


def _async_video_hook(task):
    """任务终态出口。未带回调 / 开关关闭 / 已推过 -> 静默返回（零副作用）。"""
    try:
        t = dict(task or {})
        cb = t.get("callback") or {}
        if not cb.get("url"):
            return
        cfg = AP.load_cfg(CFG)
        if not cfg.get("enabled"):
            return                       # 出口留好但关着: 不落库、不推送
        rt = _async_rt()
        store, pusher = rt["store"], rt["pusher"]
        rec_tid = str(t.get("client_task_id") or t.get("id") or "")
        if not rec_tid:
            return
        _port = CFG.get("port", 8799)
        _host = CFG.get("host", "127.0.0.1")
        _file = t.get("file")
        video = {"mime": "video/mp4", "file": _file,
                 "local_path": t.get("local_path"),
                 "url": t.get("url"),
                 "local_url": t.get("local_url") or (
                     "http://%s:%s/files/%s" % (_host, _port, urllib.parse.quote(_file))
                     if _file else None),
                 "bytes": None, "sha256": None}
        p = t.get("local_path")
        if p and os.path.isfile(p):
            try:
                with open(p, "rb") as f:
                    raw = f.read()
                video["bytes"] = len(raw)
                video["sha256"] = hashlib.sha256(raw).hexdigest()
                limit = int(cfg.get("max_inline_bytes") or 0)
                if cfg.get("inline_video") and not (limit > 0 and len(raw) > limit):
                    video["b64"] = base64.b64encode(raw).decode("ascii")
            except Exception as e:
                video["read_error"] = str(e)[:120]
        if not store.get(rec_tid):
            store.create(rec_tid, kind="video", model=t.get("model"),
                         requested_model=t.get("requested_model"),
                         callback={"url": cb.get("url"), "token": cb.get("token")})
        store.update(rec_tid,
                     status=("succeeded" if t.get("status") == "completed" else "failed"),
                     finished_at=int(time.time()), model=t.get("model"),
                     requested_model=t.get("requested_model"), error=t.get("error"),
                     callback={"url": cb.get("url"), "token": cb.get("token")},
                     result={"video": video, "cost_sec": None,
                             "gateway": {"group": t.get("group"),
                                         "model": t.get("model"),
                                         "gateway_task_id": t.get("id")}})
        pusher.submit(rec_tid)
    except Exception as e:
        _async_log("视频回调出口异常 task=%s: %s", (task or {}).get("id"), e)


def _finish_video(task, url):
    """下载落盘并标记完成。"""
    _aid = task.get("_activity_id")
    if _aid and ACT is not None:
        ACT.step(_aid, "视频已就绪, 开始下载落盘: %s" % ((url or "")[:80]),
                 status="info")
    output_dir = CFG.get("output_dir") or gw_core.path_of("outputs", "videos")
    os.makedirs(output_dir, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    short = uuid.uuid4().hex[:6]
    prefix = (task.get("abbr") + "-") if task.get("abbr") else ""
    fname = f"vid-{prefix}{stamp}-{short}.mp4"
    # 绝对路径: local_path 要给同机调用方直接读，相对路径会挂在他们自己的工作目录上
    dest = os.path.abspath(os.path.join(output_dir, fname))

    ok, info = gw_core.download_to_file(url, dest, timeout=600, log=LOG)
    if ok:
        log("视频已落盘: %s (%s bytes)", dest, info)
        _update_task(task["id"], status="completed", url=url,
                     local_path=dest, file=fname,
                     local_url=f"http://{CFG.get('host','127.0.0.1')}:{CFG.get('port',8799)}/files/{fname}",
                     progress=100, completed_at=int(time.time()))
        _async_video_hook(get_task(task["id"]))     # 回调出口（默认关闭，无回调字段时直接返回）
        if _aid and ACT is not None:
            _tk = gw_core.member_key(task.get("group") or "", task.get("model") or "",
                                     task.get("key_id"))
            ACT.finish(_aid, "success", served_by=_tk, http_status=200)
    else:
        log("视频下载失败: %s", info)
        _update_task(task["id"], status="failed", url=url,
                     error=f"download failed: {info}")
        _async_video_hook(get_task(task["id"]))
        if _aid and ACT is not None:
            ACT.finish(_aid, "failed", error="download failed")


# ---------------------------------------------------------------- 提交
def submit_video(payload):
    """
    向候选上游逐个提交视频生成任务, 返回 (status, response_dict, task)
    """
    cooldowns = CFG.get("cooldown_seconds", {})
    rl_cd = cooldowns.get("rate_limited", 60)
    se_cd = cooldowns.get("server_error", 30)
    auth_cd = cooldowns.get("auth_error", 3600)
    qf_cd = cooldowns.get("queue_full", 120)
    bad_cd = cooldowns.get("invalid_request", 60)   # 4xx 硬错只做短暂降噪
    quota_cd = cooldowns.get("quota_exhausted", 1800)
    qf_retry = int(CFG.get("queue_full_retry", 0))
    qf_wait = int(CFG.get("queue_full_wait_sec", 30))
    timeout = CFG.get("submit_timeout_sec", 240)

    # 调用方传 wait=N 表示"最多愿意等 N 秒"。队满重试与后面的预算重试都必须受它约束,
    # 否则会出现 wait=30 的请求被网关扣着 132 秒 (3×30s 原地重试) 才返回的情况。
    try:
        _wait_cap = int((payload or {}).get("wait") or 0)
    except Exception:
        _wait_cap = 0
    _req_t0 = time.time()

    # 提交段"队满等待"预算 (2026-12-07)。队满是免费池的常态, 但它自己会散;
    # 旧逻辑让 wait=N 同时兼任"提交预算", 而调用方普遍传 wait=1(老网关"1 秒快速回 202"
    # 的遗留), 于是队满只发一次 POST、1~2 秒就 503 —— 无人值守时整段白失败、只能人来重跑。
    # 现在两者拆开: wait 仍管"提交成功后网关还替不替你等", 提交段的队满重试由这里单独给
    # 预算; 调用方若显式给了 >=30s 的 wait, 依然按它封顶(它比我更清楚自己剩多少)。
    try:
        _qf_budget = int(CFG.get("queue_full_budget_sec", 240) or 0)
    except Exception:
        _qf_budget = 240
    if _wait_cap >= 30:
        _qf_budget = min(_qf_budget, _wait_cap) if _qf_budget > 0 else _wait_cap

    prompt = (payload or {}).get("prompt", "")
    if not prompt or not str(prompt).strip():
        return 400, {"error": {"message": "缺少必填参数 prompt",
                               "type": "invalid_request_error"}}, None

    user_model = (payload or {}).get("model") or CFG.get("default_model")

    # 显式点名的模型 (排除 auto/default 这类"随便挑"的值)
    _explicit = str((payload or {}).get("model") or "").strip()
    if _explicit.lower() in ("auto", "default", "none", "(auto)"):
        _explicit = ""
    _strict = bool((payload or {}).get("strict_model") or CFG.get("strict_model"))

    if _explicit:
        # 显式指定: 先严格核对模型是否存在/启用, 不存在直接 400 —— 绝不静默换成别的模型。
        base = build_candidates(model_filter=_explicit)
        if not base:
            _avail = sorted({c["model"] for c in build_candidates()})
            return 400, {"error": {
                "message": "指定的模型不存在、已停用或没有可用凭证: %s%s" % (
                    _explicit,
                    ("（当前可用: " + ", ".join(_avail[:6]) + "）") if _avail else ""),
                "type": "invalid_request_error"}}, None
        if _strict:
            cands = base
        else:
            # 默认保留 fallback 链 (视频队列常满, 全链路失败才好过直接报错),
            # 但指定模型一定排在最前; 真换了模型会由路由审计标注 upstream_fallback。
            seen = {c["model"] for c in base}
            cands = base + [c for c in build_candidates()
                            if c["model"] not in seen and
                            bool(c["_group"].get("credentials"))]
    else:
        cands = build_candidates()
    if not cands:
        return 503, {"error": {"message": "没有可用的上游组或凭证",
                               "type": "no_capacity"}}, None

    # 启动活动记录: 控制面板据此实时显示「正在处理什么 / 每一步」
    # 注意: 视频任务提交后会进入异步轮询, 活动记录保持 running,
    # 由 poll_worker / _finish_video 用显式 aid 续写并最终收尾.
    _req_model = user_model or CFG.get("default_model") or ""
    _req_abbr = gw_core.model_abbr({"model": _req_model}) if _req_model else ""
    _aid = None
    if ACT is not None:
        _aid = ACT.start("video",
                         ("[%s] %s" % (_req_abbr, _req_model)) if _req_model
                         else "视频生成",
                         prompt=(str(prompt)[:120] if prompt else ""),
                         candidates=len(cands))

    # Round-robin by content hash: same prompt/model → same rotation (debugging),
    # different requests spread across keys for load balancing.
    # 只在「没点名模型」时打乱 —— 一旦调用方显式指定, 打乱会把点名的模型挤出首位,
    # 变成"没试就换了模型" (2026-11-22 实测: 指定 agnes-video 却直接落到 cogvideox)。
    if not _explicit:
        _rr_seed = (str(prompt)[:80] + "||" + str(user_model or "")).encode("utf-8", errors="replace")
        _rr_offset = gw_core.rotation_offset(len(cands), salt="video:%s" % (user_model or ""))
        if _rr_offset is None:
            _rr_offset = int(hashlib.sha256(_rr_seed).hexdigest(), 16) % max(len(cands), 1)
        if _rr_offset:
            cands = cands[_rr_offset:] + cands[:_rr_offset]

    attempts = []
    tried = 0
    submitted_total = 0   # 真正向上游发过 POST 的次数 (含重试轮), 用于区分"全冷却"与"真的都试过了"
    novai_charged = [False]  # 单次请求内对 NovAI 只记账一次 (视频单独 5/天)

    # 候选按组归拢 (2026-12-08)。build_candidates 的排序是 (成员 order, key_id, model),
    # 于是同一个 key 序号会跨组交错: g1k0, g2k0, g1k1, g2k1。队满重试要的是
    # "这个组的 key 全试完再换下一组", 所以按"组首次出现的次序"做一次稳定排序:
    # 组内仍保持原来的 order/key 顺序, 组的先后(点名模型在前)也不变。
    _gorder = {}
    for _c in cands:
        _gorder.setdefault(_c["_group"].get("name"), len(_gorder))
    cands.sort(key=lambda c: _gorder[c["_group"].get("name")])

    # 队满重试按"轮"走, 不按"组"死磕 (2026-12-08)。
    # 旧逻辑把同一个 (组, 模型) 的几把 key 当成一个小轮回, 在这一组里原地等
    # 30/60/120 秒, 把 240s 提交预算全烧在第一个组上: 实测国内站两把 key 都 503 之后,
    # 还要再等 180 秒才轮到国际站, 整段 3m33s 才失败 —— 而另一组可能当时就有空位。
    # 现在: 一轮 = 按候选顺序把每个组、每把 key 各试一次(组内 key 全部试完才换下一组);
    # 组满了立刻换下一组, 但"换下一组"这一步仍按原来的间隔退避(见 _switch_wait)。
    _qf_rounds = qf_retry + 1

    # 组与组之间仍然按原来的间隔走 (2026-12-08)。
    # 整轮轮转把"换个组试试"做到 0 秒切换, 但国内站免费账号有分钟级速率限制,
    # 30 秒内连着打两轮就会撞 429 (撞上要冷却 60s, 比等还慢); 上游队列本来也是
    # "等一会儿才有位子"。所以切组时照旧退避: 30 -> 60 -> 120 -> 120 (封顶),
    # 同一个组内部的几把 key 不等待 —— 那是一次轮询, 不该被人为拖慢。
    # 整轮回到第一个组也算一次切组 (上一组 -> 首个组), 所以不再额外加"整轮等待"。
    _sw = [0]            # 本次请求已经等过几次切组
    _last_g = [None]     # 上一次真正发了 POST 的组名
    _last_rnd = [-1]     # 上一次真正发了 POST 的轮次
    _stop = [False]

    def _switch_wait(next_g):
        """切组前按原节奏退避一次; 预算/调用方 wait 不够就收手。"""
        w = qf_wait * min(2 ** _sw[0], 4)
        if _qf_budget and (time.time() - _req_t0 + w) > _qf_budget:
            log("队满提交预算 %ds 已用 %.0fs, 再等 %ds 会超支, 收手回真实状态",
                _qf_budget, time.time() - _req_t0, w)
            return False
        if _wait_cap >= 30 and (time.time() - _req_t0 + w) > _wait_cap:
            log("调用方 wait=%ds 不足, 放弃等待 %ds (已用 %.0fs)",
                _wait_cap, w, time.time() - _req_t0)
            return False
        log("切到下一组 %s, 等待 %ds (第 %d 次切组, 已用 %.0fs)",
            next_g, w, _sw[0] + 1, time.time() - _req_t0)
        time.sleep(w)
        _sw[0] += 1
        return True

    def _qf_busy(mkey):
        """该 key 的冷却是不是只是"队满排着"。队满冷却在本次请求的重试轮里放行,
        否则第二轮开始所有 key 都还在 120s 冷却里, 会一轮都发不出去。"""
        reason = (CD.reason.get(mkey) or "")
        return reason.startswith("queue full") or reason.startswith("retry queue_full")

    for _rnd in range(_qf_rounds):
        _round_tried = 0
        for m in cands:
            g = m["_group"]
            # 组级轮数上限: 国内站免费账号有分钟级速率限制 (429 rate_limit_exceeded),
            # 一轮接一轮地打很容易把它撞出来, 撞到反而要冷却 60s。默认跟全局一样,
            # 配置里给需要的组单独调小 (如 agnes-cn-video: 2)。
            if _rnd >= int(g.get("queue_full_max_rounds") or _qf_rounds):
                continue
            mk = gw_core.member_key(g["name"], m["model"], m.get("_key_id"))
            if not (CD.available(mk) or (_rnd > 0 and _qf_busy(mk))):
                if _rnd == 0:
                    # 冷却中属于「暂时忙」，不是配额耗尽。此前这一条缺 transient 标记，
                    # all_congested 判定为 False → 整个请求被回成 429 insufficient_quota
                    # 「所有视频上游均不可用 (已尝试 0 个)」，上游其实只是 120s 冷却。
                    attempts.append({"member": mk, "status": "cooldown",
                                     "error": "cooldown",
                                     "transient": True,
                                     "retry_in": round(CD.remaining(mk)),
                                     "reason": CD.reason.get(mk, "")})
                continue

            tried += 1
            # NovAI 视频组: 单独每日 5 次额度
            if g["name"] == "novai-video" and not novai_charged[0]:
                ok, qmsg, _u, _l = NOVAI.reserve("video")
                if not ok:
                    if _rnd == 0:
                        attempts.append({"member": mk, "status": "novai_quota",
                                         "error": qmsg, "transient": False})
                    CD.set(mk, 1800, "novai daily quota exhausted")
                    continue
                novai_charged[0] = True
            base = g.get("base_url", "").rstrip("/")
            ep = m.get("endpoint") or g.get("endpoint") or "/videos"
            if not ep.startswith("/"):
                ep = "/" + ep
            url = base + ep

            fwd = normalize_video_params(payload, m)

            # B: 限制维度硬筛 —— 时长/分辨率超出模型上限则跳过(不发请求)
            _ms = int(m.get("max_seconds", 0) or 0)
            if _ms > 0 and int(fwd.get("seconds", 0) or 0) > _ms:
                if _rnd == 0:
                    attempts.append({"member": mk, "status": "duration_exceeds",
                                     "error": "request %ss exceeds model max_seconds %d"
                                              % (fwd.get("seconds"), _ms), "transient": False})
                continue
            _mp = int(m.get("max_pixels", 0) or 0)
            if _mp > 0:
                _px = gw_core.parse_size_pixels(fwd.get("_size_pixel") or fwd.get("size") or "")[2]
                if _px > _mp:
                    if _rnd == 0:
                        attempts.append({"member": mk, "status": "size_exceeds",
                                         "error": "request %s exceeds model max_pixels %d"
                                                  % (fwd.get("_size_pixel"), _mp), "transient": False})
                    continue

            _hdrs = {"Content-Type": "application/json"}
            if m.get("_key"):
                _hdrs["Authorization"] = "Bearer " + str(m["_key"])
            for hk, hv in (g.get("extra_headers") or {}).items():
                _hdrs[hk] = hv
            # 换组 (或整轮回首) 才按原节奏等一次; 同组内的下一把 key 立刻试
            _gname = g.get("name")
            if _last_g[0] is not None and (_gname != _last_g[0] or _last_rnd[0] != _rnd):
                if not _switch_wait(_gname):
                    _stop[0] = True
                    break
            _last_g[0] = _gname
            _last_rnd[0] = _rnd
            if _aid:
                ACT.step(_aid, "尝试 %s" % mk, status="attempt")
            started = time.time()
            with _group_lock(g.get("name")):
                status, body, resp_headers = gw_core.http_post_json(
                    url, _hdrs, _strip_internal(fwd), timeout=timeout)
            cost = round(time.time() - started, 2)
            _round_tried += 1
            submitted_total += 1

            if status == 200:
                try:
                    data = json.loads(body)
                except Exception:
                    data = {}

                # 上游可能直接给 url, 也可能给 video_id 走异步
                vid_url = (data.get("url")
                           or (data.get("data") or [{}])[0].get("url")
                           if isinstance(data.get("data"), list) else data.get("url"))
                upstream_id = data.get("video_id") or data.get("id") or data.get("task_id")

                task = _new_task(payload, m)
                task["attempts"] = attempts
                task["upstream_task_id"] = upstream_id
                task["_activity_id"] = _aid
                _update_task(task["id"], upstream_task_id=upstream_id)

                if vid_url:
                    _update_task(task["id"], status="processing",
                                 upstream_url=vid_url, progress=50)
                    _finish_video(task, vid_url)
                else:
                    _update_task(task["id"], status="processing", progress=10)

                if KEY_STATS:
                    KEY_STATS.record(mk, "ok")
                abbr = gw_core.model_abbr(m)
                log("SUBMIT OK via %s (%.2fs) task=%s upstream=%s",
                    mk, cost, task["id"], upstream_id)

                if _aid and ACT is not None:
                    ACT.relabel(_aid, "[%s] %s" % (abbr, m["model"]))
                return 202, dict(get_task(task["id"])), task

            # ---- 失败分类 ----
            snippet = (body or "")[:300]
            cd_sec = se_cd
            if gw_core.is_auth_error(status, body):
                if KEY_STATS:
                    KEY_STATS.record(mk, "auth_error")
                cd_sec = auth_cd
                CD.set(mk, cd_sec, f"auth {status}")
                kind = "auth_error"
            elif gw_core.is_queue_full(status, body):
                if KEY_STATS:
                    KEY_STATS.record(mk, "queue_full")
                cd_sec = qf_cd
                CD.set(mk, cd_sec, f"queue full {status}")
                kind = "queue_full"
            elif gw_core.is_rate_limited(status, body):
                if KEY_STATS:
                    KEY_STATS.record(mk, "rate_limited")
                cd_sec = gw_core.get_retry_after(resp_headers, rl_cd, body)
                CD.set(mk, cd_sec, f"rate limited {status}")
                kind = "rate_limited"
            elif gw_core.is_model_not_found(status, body):
                if KEY_STATS:
                    KEY_STATS.record(mk, "model_not_found")
                cd_sec = 1800
                CD.set(mk, cd_sec, f"model not found {status}")
                kind = "model_not_found"
            elif gw_core.is_server_error(status):
                if KEY_STATS:
                    KEY_STATS.record(mk, "server_error")
                cd_sec = se_cd
                CD.set(mk, cd_sec, f"server error {status}")
                kind = "server_error"
            elif 400 <= status < 500:
                # 4xx 客户端/合同错误 (参数写错、未带参考帧、mode 不被接受…): 硬错,
                # 不是"上游忙"。以前落进 else 被当成 network_error(=瞬时),
                # 于是: ①整组被冷却 → 后续请求全撞冷却 ②失败语义变成"队列满/稍后重试",
                # 调用方看到的是"所有上游都在忙"而不是真正的 400 原因。
                # 冷却只做短暂降噪 (invalid_request, 默认 60s), 不能按小时算。
                if KEY_STATS:
                    KEY_STATS.record(mk, "invalid_request")
                cd_sec = bad_cd
                CD.set(mk, cd_sec, f"client error {status}")
                kind = "invalid_request"
            else:
                if KEY_STATS:
                    KEY_STATS.record(mk, "network_error")
                cd_sec = se_cd
                CD.set(mk, cd_sec, f"http {status}")
                kind = "network_error"

            # 4xx 里如果上游报了具体素材上限(max_images / max_videos / max_audios),
            # 顺手落库: 下次同一 model 直接按这个数截断, 不再撞同一句 400。
            if kind == "invalid_request":
                _learn_from_error(m, status, body, fwd)

            if LOG:
                LOG.warning("SUBMIT FAIL %s (%s, %s, %.2fs): %s",
                            mk, kind, status, cost, snippet)
            # transient: 本次失败是否属于「暂时忙」(限流/队列满/5xx/网络抖动)。
            # 全部失败时据此区分 503(稍后重试) 与 429(真不可用)。
            attempts.append({"member": mk, "status": status, "error": kind,
                             "cost": cost, "detail": snippet,
                             "retry_in": round(cd_sec) if cd_sec else None,
                             "transient": (
                                 kind in TRANSIENT_KINDS
                                 or (status == 0
                                     and gw_core.is_transient_network(body))
                             )})

            # 合同错误与 key / 域名无关：同一条 400（参数写错、参考图超限、mode 不被接受）
            # 换 key、换域名只会把同一句错话重放 3~6 次。
            # 2026-12-17 实测：⑨ 每段 6 张参考图，images>5 的 400 被 3 把 key × 2 个域名
            # 重放，每段白烧 1~3 分钟才回失败。这里立刻收口，把上游原文交给调用方。
            if kind == "invalid_request":
                _stop[0] = True
                break

        # 这一轮一个 POST 都没发出去(候选全在冷却里) → 先看是不是"队满冷却快到期"。
        # 2026-12-08 实测: 07:05:12 那次请求一个 POST 都没发 —— 上一分钟 07:04:33
        # 三把国际站 key 刚被判队满(冷却 120s), 两把国内站也是。这里直接 break
        # 交给二阶段, 二阶段睡了 81s 去等冷却, 结果离到期还差 2s, 一把都没发出去
        # 就回 503, 整段 1m21s 白费。差几秒的冷却不该让整次请求失败。
        if _stop[0]:
            break
        if _round_tried == 0:
            _cool = [a.get("retry_in") for a in attempts
                     if a.get("status") == "cooldown"
                     and isinstance(a.get("retry_in"), (int, float))]
            _cw = (min(_cool) + 2) if _cool else 0      # +2s: retry_in 是四舍五入值
            _left = None
            if _qf_budget > 0:
                _left = _qf_budget - (time.time() - _req_t0)
            if _wait_cap >= 30:
                _wl = _wait_cap - (time.time() - _req_t0)
                _left = _wl if _left is None else min(_left, _wl)
            if _cool and 0 < _cw <= 150 and (_left is None or _cw <= _left):
                log("候选全在队满冷却中, 等 %ds 冷却到期再试 (第 %d/%d 轮, 已用 %.0fs)",
                    round(_cw), _rnd + 1, _qf_rounds, time.time() - _req_t0)
                time.sleep(_cw)
                continue
            break

    # 全部失败时区分语义:
    #   - 全是「队列满/限流/5xx/冷却中」-> 进入预算重试循环 (视频任务重跑代价高, 默认关)
    #     (智谱免费视频几乎全天 429, Agnes 队列常满, 这两者都是暂时的)
    #   - 其它 (鉴权失败/配额耗尽/模型不存在) -> 429 真不可用
    retry_vals = [a.get("retry_in") for a in attempts
                  if a.get("transient")
                  and isinstance(a.get("retry_in"), (int, float))]
    all_congested = bool(attempts) and all(a.get("transient") for a in attempts)

    # 存在硬错误 (客户端 4xx / 鉴权) 且并非整体拥塞 -> 把上游真实错误码与原因返回调用方。
    # 否则调用方只会看到 429「所有上游均不可用」, 完全猜不到是自己参数写错了。
    if not all_congested:
        hard = [a for a in attempts
                if a.get("error") in ("invalid_request", "auth_error")]
        if hard:
            st = int(hard[0].get("status") or 400)
            if not (400 <= st < 500):
                st = 400
            etype = ("invalid_request_error"
                     if hard[0].get("error") == "invalid_request" else "auth_error")
            if _aid:
                ACT.finish_with_keys(_aid, "failed", attempts=hard,
                                     error="upstream rejected request")
            return st, {"error": {
                "message": (hard[0].get("detail") or "上游拒绝请求")[:500],
                "type": etype,
                "member": hard[0].get("member"),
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
            # 提交段的总时长必须由同一个预算收口: 队满重试已经花掉 210s,
            # 外层预算再给 300s 就成了 510s, 比调用方 300s 的 POST 超时还长 ——
            # 调用方先断、拿不到 id, 网关这边却还在提, 结果就是一个没人认领的任务。
            # 所以这里按 queue_full_budget_sec 的剩余量(以及调用方显式 wait)夹住。
            _submit_left = None
            if _qf_budget > 0:
                _submit_left = _qf_budget - int(time.time() - _req_t0)
            if _wait_cap >= 30:
                _wl = _wait_cap - int(time.time() - _req_t0)
                _submit_left = _wl if _submit_left is None else min(_submit_left, _wl)
            if _submit_left is not None:
                budget = min(budget, max(0, _submit_left))
            if budget <= 0:
                log("提交段预算 %ds 已被队满重试用掉 %.0fs, 跳过预算重试",
                    _qf_budget, time.time() - _req_t0)
                budget = 0
            log("all %d 候选临时失败, 启动预算 %ds 内部重试 (最多 %d 轮, 间隔 %ds)",
                tried, budget, max_retries_total, interval)
            attempt_rounds = 0
            deadline = time.monotonic() + budget
            more_attempts = []
            while attempt_rounds < max_retries_total and time.monotonic() < deadline:
                # +2s: retry_in 是四舍五入到秒的值, 按它睡得刚刚好会在到期前
                # 2 秒醒过来, 一把都发不出去 (2026-12-08 实测 81s 白等就栽在这)。
                wait_secs = max(interval, min(retry_vals) + 2) if retry_vals else interval
                sleep_end = time.monotonic() + wait_secs
                if sleep_end > deadline:
                    break
                time.sleep(max(0, sleep_end - time.monotonic()))
                # 重新构建候选并再跑一轮 (CD 已随时间推进更新)
                extra = []
                if user_model:
                    extra = build_candidates(model_filter=user_model)
                    seen_models = {c["model"] for c in cands}
                    extra = [c for c in extra if c["model"] not in seen_models
                             and bool(c["_group"].get("credentials"))]
                else:
                    extra = build_candidates()
                cands += extra
                # 同主循环: 点名模型时保持优先级, 不打乱 (counter 优先)
                if not _explicit:
                    rr_off = gw_core.rotation_offset(len(cands), salt="video:%s" % (user_model or ""))
                    if rr_off is None:
                        rr_off = int(hashlib.sha256(_rr_seed).hexdigest(), 16) % max(len(cands), 1)
                    if rr_off:
                        cands = cands[rr_off:] + cands[:rr_off]
                # 单轮重试 (复用原有主循环逻辑, 只跑不成功的候选)
                more_attempts = []      # 每轮独立记账, 避免跨轮重复 extend
                round_tried = 0
                for m in cands:
                    g = m["_group"]
                    mk = gw_core.member_key(g["name"], m["model"], m.get("_key_id"))
                    if not CD.available(mk):
                        more_attempts.append({"member": mk, "status": "cooldown",
                                              "error": "cooldown", "transient": True,
                                              "retry_in": round(CD.remaining(mk)),
                                              "reason": CD.reason.get(mk, "")})
                        continue
                    round_tried += 1
                    submitted_total += 1
                    ep = m.get("endpoint") or g.get("endpoint") or "/videos"
                    if not ep.startswith("/"):
                        ep = "/" + ep
                    # 必须按当前成员重新取 base_url: 主循环里的 base 是循环变量,
                    # 全候选冷却时主循环一次都没执行 -> base 根本不存在 -> NameError -> 500。
                    # (2026-11-22: 5xx 全是这条, 表现为"承诺内部重试却直接 500")
                    url = (g.get("base_url") or "").rstrip("/") + ep
                    hdrs = {"Content-Type": "application/json"}
                    if m.get("_key"):
                        hdrs["Authorization"] = f"Bearer {m['_key']}"
                    for hk, hv in (g.get("extra_headers") or {}).items():
                        hdrs[hk] = hv
                    fwd2 = None
                    started_rtime = time.time()
                    try:
                        # 归一化也放进 try: 单张图/单个字段处理出错只算这次尝试失败,
                        # 不能把整个请求打成 500 (内部重试的承诺必须兜住).
                        fwd2 = normalize_video_params(payload, m)
                        with _group_lock(g.get("name")):
                            rs2, body2, rh2 = gw_core.http_post_json(
                                url, hdrs, _strip_internal(fwd2), timeout=timeout)
                        cost2 = round(time.time() - started_rtime, 2)
                        if rs2 == 200:
                            if _aid:
                                ACT.step(_aid, "重试 %s 成功" % mk, status="attempt")
                            data2 = json.loads(body2) if body2 else {}
                            vid_url2 = (data2.get("url")
                                        or (data2.get("data") or [{}])[0].get("url")
                                        if isinstance(data2.get("data"), list) else data2.get("url"))
                            tid2 = (data2.get("video_id") or data2.get("id")
                                    or data2.get("task_id")
                                    or (data2.get("data") or [{}])[0].get("id"))
                            if tid2 or vid_url2:
                                # 活动不能在这里收尾 (2026-12-08 用户反馈"重试成功了没下文"):
                                # 以前提交成功当场 ACT.finish → 记录停在 8:18:46 的 2m19s,
                                # 之后的上游轮询、下载落盘、成片全进不了这条记录, 看上去就是
                                # "成功了但没了"。改成把活动挂到任务上, 由 _finish_video 收尾,
                                # 与主路径完全一致。
                                t_new = _new_task(fwd2 or payload, m)
                                t_new["_activity_id"] = _aid
                                t_new["attempts"] = attempts + more_attempts
                                if _aid:
                                    ACT.relabel(_aid, "[%s] %s" % (gw_core.model_abbr(m), m["model"]))
                                if vid_url2:
                                    _update_task(t_new["id"], status="processing", progress=50,
                                                 upstream_task_id=tid2, upstream_url=vid_url2)
                                    _finish_video(t_new, vid_url2)
                                else:
                                    _update_task(t_new["id"], status="processing", progress=5,
                                                 upstream_task_id=tid2)
                                # 这条日志以前缺失: 预算重试轮的成功不落 SUBMIT OK,
                                # 事后查日志会以为"没提交成功"。
                                log("SUBMIT OK via %s (%.2fs) task=%s upstream=%s (预算重试轮)",
                                    mk, cost2, t_new["id"], tid2)
                                return 202, dict(get_task(t_new["id"])), t_new
                        else:
                            # 重试轮的非 200 以前被静默丢掉: 既不改冷却也不记录,
                            # 上层看到的就是"重试了但什么都没发生"。这里如实记账。
                            _snip2 = (body2 or "")[:300]
                            if gw_core.is_queue_full(rs2, body2):
                                _cd2, _err2 = qf_cd, "queue_full"
                            elif gw_core.is_rate_limited(rs2, body2):
                                _cd2, _err2 = gw_core.get_retry_after(rh2, rl_cd, body2), "rate_limited"
                            elif gw_core.is_auth_error(rs2, body2):
                                _cd2, _err2 = auth_cd, "auth_error"
                            elif gw_core.is_server_error(rs2):
                                _cd2, _err2 = se_cd, "server_error"
                            elif 400 <= rs2 < 500:
                                _cd2, _err2 = bad_cd, "invalid_request"
                            else:
                                _cd2, _err2 = se_cd, "network_error"
                            CD.set(mk, _cd2, f"retry {_err2} {rs2}")
                            if _err2 == "invalid_request":
                                _learn_from_error(m, rs2, body2, fwd2)
                            if LOG:
                                LOG.warning("RETRY FAIL %s (%s, %s, %.2fs): %s",
                                            mk, _err2, rs2, cost2, _snip2)
                            more_attempts.append({
                                "member": mk, "status": rs2, "error": _err2,
                                "cost": cost2, "detail": _snip2,
                                "retry_in": round(_cd2) if _cd2 else None,
                                "transient": _err2 in TRANSIENT_KINDS})
                    except Exception as e:
                        cost2 = round(time.time() - started_rtime, 2)
                        if LOG:
                            LOG.warning("重试异常 %s: %s", mk, e)
                        CD.set(mk, se_cd, "exception")
                        round_tried += 1
                        more_attempts.append({"member": mk, "status": 0, "error": "exception",
                                              "cost": cost2, "detail": str(e)[:300], "transient": True})
                if round_tried == 0:
                    # 还是全在冷却: 差几秒到期就再等一小段, 不要白睡一轮再回 503
                    _cool2 = [CD.remaining(gw_core.member_key(m["_group"].get("name"),
                                                              m["model"], m.get("_key_id")))
                              for m in cands]
                    _cool2 = [x for x in _cool2 if x and x > 0]
                    if _cool2 and attempt_rounds < max_retries_total:
                        _w2 = min(_cool2) + 2
                        if time.monotonic() + _w2 <= deadline:
                            log("二阶段: 候选仍在冷却, 再等 %ds 后重试", round(_w2))
                            time.sleep(_w2)
                            attempt_rounds += 1
                            continue
                    break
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
            # 一次 POST 都没发出去 = 候选全在冷却 -> upstream_cooling (调用方应"等"而不是"换")
            cooling = (submitted_total == 0)
            return 503, {
                "error": {
                    "message": ("所有视频上游冷却中, 请 %d 秒后重试" % retry_in)
                               if cooling else
                               ("上游视频队列已满, 请 %d 秒后重试 (已尝试 %d 个, 重试 %d 轮)"
                                % (retry_in, tried + sum(1 for a in more_attempts if a.get('status') != 'cooldown'), attempt_rounds)),
                    "type": "upstream_cooling" if cooling else "upstream_queue_full",
                    "retry_after_sec": retry_in,
                    "queue_full_budget_sec": _qf_budget,
                    "submit_waited_sec": int(time.time() - _req_t0),
                    "attempts": attempts,
                }
            }, None

        # 无 _retry 配置, 退回原逻辑
        retry_in = int(max(retry_vals)) if retry_vals else qf_cd
        if _aid:
            ACT.finish_with_keys(_aid, "failed", attempts=attempts,
                                 error="upstream congested")
        cooling = (submitted_total == 0)
        return 503, {
            "error": {
                "message": ("所有视频上游冷却中, 请 %d 秒后重试" % retry_in)
                           if cooling else
                           ("上游视频队列已满, 请 %d 秒后重试 (已尝试 %d 个)"
                            % (retry_in, tried)),
                "type": "upstream_cooling" if cooling else "upstream_queue_full",
                "retry_after_sec": retry_in,
                "queue_full_budget_sec": _qf_budget,
                "submit_waited_sec": int(time.time() - _req_t0),
                "attempts": attempts,
            }
        }, None

    if _aid:
        ACT.finish_with_keys(_aid, "failed", attempts=attempts,
                             error="all upstream unavailable")
    return 429, {
        "error": {
            "message": "所有视频上游均不可用 (已尝试 %d 个)" % tried,
            "type": "insufficient_quota",
            "attempts": attempts,
        }
    }, None


# ---------------------------------------------------------------- 轮询
def _poll_once(task):
    """轮询一次上游任务状态。返回 (done, error)。"""
    gname = task.get("group")
    group = None
    for g in CFG.get("groups", []):
        if g.get("name") == gname:
            group = g
            break
    if not group:
        return True, f"组 {gname} 已不存在"

    upstream_id = task.get("upstream_task_id")
    if not upstream_id:
        return True, "上游未返回 video_id, 无法轮询"

    base = group.get("base_url", "").rstrip("/")
    pcfg = group.get("poll") or {}
    mode = (pcfg.get("mode") or "query").lower()

    if mode == "path":
        # 结果地址里带 {id} 占位 (如智谱 /async-result/{id})
        tpl = pcfg.get("url") or (base + "/async-result/{id}")
        url = tpl.replace("{id}", urllib.parse.quote(str(upstream_id), safe="")) \
                 .replace("{model}", urllib.parse.quote(str(task.get("model") or ""), safe=""))
    else:
        # 查询串模式 (如 Agnes /agnesapi?video_id=&model_name=)
        tpl = pcfg.get("url") or (base.removesuffix("/v1") + "/agnesapi")
        raw = pcfg.get("params") or {"video_id": "{id}", "model_name": "{model}"}
        params = {}
        for k, v in raw.items():
            s = str(v).replace("{id}", str(upstream_id))
            s = s.replace("{model}", str(task.get("model") or ""))
            params[k] = s
        url = tpl + ("?" + urllib.parse.urlencode(params) if params else "")

    # 取该成员对应的 key
    key_val = None
    creds = gw_core.build_credential_list(group)
    for cid, kv, _ in creds:
        if cid == task.get("key_id"):
            key_val = kv
            break
    if key_val is None and creds:
        key_val = creds[0][1]

    headers = {}
    if key_val:
        headers["Authorization"] = f"Bearer {key_val}"

    status, body, resp_headers = gw_core.http_get_json(
        url, headers, timeout=CFG.get("poll_timeout_sec", 20))

    if status != 200:
        # 429/503 视为仍在排队, 不算终态失败
        if status in (429, 503):
            return False, None
        return True, f"poll http {status}: {(body or '')[:200]}"

    try:
        result = json.loads(body)
    except Exception:
        return True, f"poll invalid json: {(body or '')[:200]}"

    # 结果字段/状态字段由配置描述, 兼容各家命名差异
    final_url = gw_core.dig_path(result, pcfg.get("url_path") or "") \
        or result.get("video_url") or result.get("output_url") or result.get("url")

    st = str(gw_core.dig_path(result, pcfg.get("status_path") or "")
             or result.get("status") or "").lower()
    done_vals = [str(x).lower() for x in (pcfg.get("done_values")
                                          or ["success", "succeed", "completed", "complete"])]
    fail_vals = [str(x).lower() for x in (pcfg.get("fail_values")
                                          or ["fail", "failed", "error", "failed_permanent"])]

    if final_url:
        if ACT is not None and task.get("_activity_id"):
            ACT.step(task["_activity_id"], "轮询到结果, 准备下载", status="ok")
        _finish_video(task, final_url)
        return True, None
    if st in fail_vals:
        return True, f"上游任务失败: {result.get('error') or result}"
    if st in done_vals:
        # 状态说完成了却没给地址 -> 判定为失败, 避免无限轮询
        return True, f"上游标记完成但未返回视频地址: {result}"
    return False, None


def _poll_apply(task):
    """轮询一次并把终态**真正落地**。

    改造前 poll_worker 直接丢掉 _poll_once 的 (done, error)：上游报失败时任务
    永远停在 processing，只能等 task_max_wait_sec 超时才落 failed —— 白白多等
    十几分钟，回调也就发不出去。成功分支由 _finish_video 自己写回，这里只补失败。
    """
    done, err = _poll_once(task)
    if not (done and err):
        return done, err
    cur = get_task(task["id"]) or {}
    if cur.get("status") != "processing":
        return done, err               # 已被别处收尾（下载完成/取消），不覆盖
    if ACT is not None and task.get("_activity_id"):
        try:
            ACT.finish(task["_activity_id"], "failed", error=err)
        except Exception:
            pass
    _update_task(task["id"], status="failed", error=err)
    _async_video_hook(get_task(task["id"]))
    return done, err


def _poll_tick(ex, inflight, inflight_lock, now):
    """一轮轮询调度: 把 processing 中的任务提交给线程池, 同一任务不重复提交。

    抽成独立函数是为了能离线测「同一任务两轮只提交一次」, 不必起真线程。
    ex 只需有 submit(fn) 方法。
    """
    max_sec = CFG.get("task_max_wait_sec", 900)
    with TASKS_LOCK:
        pending = [dict(t) for t in TASKS.values() if t.get("status") == "processing"]
    submitted = 0
    for t in pending:
        # 每任务可以有自己上限 (调用方传 max_wait_sec), 没传才用全局
        _lim = int(t.get("timeout_sec") or max_sec or 900)
        # 停机时间不算在任务等待里 (2026-12-08): 网关关着的这段时间, 任务既没被轮询
        # 也没被放弃, 重启后不该因为"创建超过 15 分钟"就直接判失败、把上游成片丢掉。
        _paused = int(t.get("_paused_sec") or 0)
        if now - t.get("created_at", now) - _paused > _lim:
            if ACT is not None and t.get("_activity_id"):
                ACT.finish(t["_activity_id"], "failed", error=f"任务超时 (>{_lim}s)")
            _update_task(t["id"], status="failed", error=f"任务超时 (>{_lim}s)")
            _async_video_hook(get_task(t["id"]))
            continue
        with inflight_lock:
            if t["id"] in inflight:
                continue
            inflight.add(t["id"])

        def _job(task=t):
            try:
                _poll_apply(task)
            except Exception as e:
                log("轮询异常 task=%s: %s", task.get("id"), e)
            finally:
                with inflight_lock:
                    inflight.discard(task["id"])

        try:
            ex.submit(_job)
            submitted += 1
        except Exception as e:
            with inflight_lock:
                inflight.discard(t["id"])
            log("轮询提交失败 task=%s: %s", t.get("id"), e)
    return submitted


def _drain_wait(max_sec):
    """等在飞的轮询/下载结束 (最多 max_sec 秒), 返回是否已清空。"""
    end = time.time() + max(0, max_sec)
    while time.time() < end:
        with _INFLIGHT_LOCK:
            n = len(_INFLIGHT)
        if n == 0:
            return True
        time.sleep(0.5)
    with _INFLIGHT_LOCK:
        return len(_INFLIGHT) == 0


def poll_worker():
    """后台线程: 定期推进所有 processing 中的任务。

    2026-12-06: 从"单线程串行"改成小线程池。以前 _poll_once 里的 GET 超时是 60s,
    一个卡住的上游会把后面所有任务一起堵死, 10 个任务就是 10 分钟。
    2026-12-08: 加 STOP_EVENT —— 停机时不再领新任务, 等在飞的最多 stop_drain_sec 秒。
    """
    interval = CFG.get("poll_interval_sec", 10)
    workers = int(CFG.get("poll_workers", 4) or 4)
    ex = ThreadPoolExecutor(max_workers=max(1, workers), thread_name_prefix="vpoll")
    inflight = _INFLIGHT          # 与 /admin/shutdown 共用同一份, 便于停机时等它清空
    inflight_lock = _INFLIGHT_LOCK
    tick = 0
    while not STOP_EVENT.wait(interval):
        try:
            _poll_tick(ex, inflight, inflight_lock, int(time.time()))
            tick += 1
            _hb_tick()
            # 每 30 轮(约 5 分钟)清一次过期终态任务, 避免 TASKS 无限增长
            if tick % 30 == 0:
                _prune_tasks()
        except Exception as e:
            log("轮询线程异常: %s", e)
    # 收到停机信号: 等在飞任务落盘, 再退出
    drain = float(CFG.get("stop_drain_sec", 45) or 45)
    with _INFLIGHT_LOCK:
        pending = len(_INFLIGHT)
    if pending:
        log("停机中: 等待 %d 个在飞任务完成 (最多 %.0fs)", pending, drain)
    ok = _drain_wait(drain)
    log("停机: 在飞任务%s", "已全部完成" if ok else "未全部完成, 下次启动续跑")
    _hb_tick("stopped")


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
    with TASKS_LOCK:
        tasks = list(TASKS.values())
    summary = {}
    for t in tasks:
        summary[t.get("status", "?")] = summary.get(t.get("status", "?"), 0) + 1
    return {
        "service": "video-gateway",
        "uptime_sec": int(time.time()) - START_TS,
        "host": CFG.get("host"),
        "port": CFG.get("port"),
        "output_dir": CFG.get("output_dir"),
        "default_model": CFG.get("default_model"),
        "total_members": sum(g["members_total"] for g in groups),
        "groups": groups,
        # 主备域名守卫的运行态: 每个组当前走哪个域名、探测是否通过
        "host_guard": host_guard.snapshot(),
        "tasks_total": len(tasks),
        "tasks_by_status": summary,
        "key_stats": (KEY_STATS.stats if KEY_STATS else {}),
    }


def models_payload():
    out = []
    for g in EG.active_groups(CFG.get("groups", [])):
        creds = gw_core.build_credential_list(g)
        if not creds:
            continue
        for m in EG.active_members(g):
            out.append({
                "id": m.get("model"),
                "object": "model",
                "created": START_TS,
                "owned_by": g.get("name"),
                "type": "video",
                "seconds": m.get("seconds", {"min": 4, "max": 12}),
                "resolutions": m.get("resolutions", []),
                "aspect_ratios": m.get("aspect_ratios", []),
                "capabilities": m.get("capabilities") or EG.derive_capabilities(m.get("model", "")),
            })
    return {"object": "list", "data": out}


def public_task(t):
    """对外输出的任务对象 (去掉内部字段)。"""
    return {
        "id": t.get("id"),
        "object": "video",
        "status": t.get("status"),
        "model": t.get("model"),
        "group": t.get("group"),
        "prompt": t.get("prompt"),
        "progress": t.get("progress"),
        "created_at": t.get("created_at"),
        "updated_at": t.get("updated_at"),
        "completed_at": t.get("completed_at"),
        "url": t.get("url"),
        "local_path": t.get("local_path"),
        "file": t.get("file"),
        "local_url": t.get("local_url"),
        "error": t.get("error"),
    }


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
    server_version = "video-gateway/1.0"

    def log_message(self, fmt, *args):
        if LOG:
            LOG.info("HTTP %s", fmt % args)

    # ---- 工具 ----
    def _send(self, code, obj, headers=None):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        for k, v in (headers or {}).items():
            self.send_header(k, str(v))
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
            # 500 必须留下完整堆栈 —— 只把 "TypeError: xxx" 发给调用方而不落日志,
            # 事后只能靠猜 (2026-11-22 那批 500 就是这样丢了根因)。
            if LOG:
                LOG.exception("GET %s 未捕获异常: %s", self.path, e)
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e),
                                       "type": "internal_error"}})

    def _wait_task(self, tid, wait_sec):
        """同步阻塞等待任务完成。"""
        deadline = time.time() + wait_sec
        while time.time() < deadline:
            t = get_task(tid)
            if not t or t.get("status") in ("completed", "failed"):
                return t
            # 主动推一次（失败会在这里被落地成 failed，不留到超时）
            try:
                if t.get("status") == "processing":
                    _poll_apply(t)
            except Exception as e:
                log("wait 轮询异常: %s", e)
            t = get_task(tid)
            if not t or t.get("status") in ("completed", "failed"):
                return t
            time.sleep(min(10, max(1, deadline - time.time())))
        return get_task(tid)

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
    global CFG, LOG, KEY_STATS

    if not os.path.exists(CONFIG_PATH):
        print(f"[错误] 配置文件不存在: {CONFIG_PATH}")
        sys.exit(1)

    CFG = gw_core.load_config(CONFIG_PATH)
    # Enhanced: 端口可配置化 (env > enhanced-config.json > 默认), 写回 CFG 保证一致
    EG.bootstrap_port("video", CFG)
    LOG = gw_core.init_log("video-gateway", CFG.get("log_path"))

    # 主备域名守卫: 组上配了 base_urls 才生效 (agnes 国际站主/备两域名)。
    # 只改内存里的 base_url / poll.url, 不写回配置文件。
    try:
        host_guard.set_logger(LOG.info)
        host_guard.apply_all(CFG)
        host_guard.start_watcher(lambda: CFG)
    except Exception as _e:
        print("[host_guard] 初始化跳过: %r" % (_e,))

    host = CFG.get("host", "127.0.0.1")
    port = int(CFG.get("port", 8799))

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

    stats_path = CFG.get("key_stats_path") or gw_core.path_of("video-key-stats.json")
    KEY_STATS = gw_core.KeyStats(stats_path)

    if not gw_core.enforce_single_instance(host, port, LOG):
        sys.exit(1)
    gw_core.write_pid(PID_PATH)

    # 启动后台轮询线程 (先把上次进程留下的任务读回来, 否则重启后这些任务永远停在 processing)
    restored = _load_tasks()
    if restored:
        LOG.info("重启续跑: 已恢复 %d 个视频任务 (status=processing 的会继续轮询)", restored)

    # 停机补偿 (2026-12-08): 上次关机的这段时长不该算进任务等待上限, 否则停十几分钟
    # 再启动, 所有 processing 任务一上来就判超时失败, 上游成片白白丢掉。
    _cleanup_partials()
    _down = _take_downtime()
    if _down:
        with TASKS_LOCK:
            _procs = [dict(t) for t in TASKS.values() if t.get("status") == "processing"]
        for _t in _procs:
            _update_task(_t["id"],
                         _paused_sec=int(_t.get("_paused_sec") or 0) + _down)
        LOG.info("停机补偿: 本次停机约 %ds, %d 个 processing 任务的超时判定已顺延",
                 _down, len(_procs))
    _hb_tick()

    t = threading.Thread(target=poll_worker, daemon=True)
    t.start()

    total = sum(len(g.get("members", [])) for g in CFG.get("groups", []))
    LOG.info("=" * 64)
    LOG.info("视频网关  (video-gateway)")
    LOG.info("  端口 : %s:%d", host, port)
    LOG.info("  角色 : AI 视频生成 (异步任务 /v1/videos)")
    LOG.info("  PID  : %d", os.getpid())
    LOG.info("  时间 : %s", time.strftime("%Y-%m-%d %H:%M:%S"))
    LOG.info("  上游组: %d 个, 视频模型成员: %d 个",
             len(CFG.get("groups", [])), total)
    for g in CFG.get("groups", []):
        creds = gw_core.build_credential_list(g, LOG)
        LOG.info("  - %-14s %2d 模型, %d 凭证, key_ready=%s",
                 g.get("name"), len(g.get("members", [])), len(creds),
                 bool(creds))
    LOG.info("  输出目录: %s", CFG.get("output_dir"))
    LOG.info("  轮询线程已启动 (interval=%ss)", CFG.get("poll_interval_sec", 10))
    LOG.info("=" * 64)
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW("视频网关 · 端口 %d · 视频生成" % port)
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

    # 异步回调出口: 只初始化（默认 enabled=false 不推送），重启后补推未完成记录
    try:
        _rt = _async_rt()
        _n = AP.resume_pending(_rt["store"], _rt["pusher"], _async_log)
        LOG.info("  异步回调: %s（视频侧只留出口，调用方仍走轮询）, 恢复待推 %d 条",
                 "开启" if _rt["cfg"].get("enabled") else "关闭", _n)
    except Exception as _e:
        LOG.error("异步回调初始化失败: %s", _e)

    srv = RobustServer((host, port), Handler)
    _SRV["srv"] = srv
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        LOG.info("收到中断信号, 网关关闭")
    finally:
        STOP_EVENT.set()
        _drain_wait(float(CFG.get("stop_drain_sec", 45) or 45))
        srv.server_close()
        try:
            if os.path.exists(PID_PATH):
                os.remove(PID_PATH)
        except Exception:
            pass


# ============================================================================
# Enhanced Gateways · 视频网关端点注册表 (Registry)
#   异步任务协议 (POST /v1/videos -> GET /v1/videos/<id>?wait=N) 完全保持原样,
#   仅把 if/elif 分发改为注册表 + 端口可配置化 + 增强健康/路由端点。
# ============================================================================
ROUTER = Router("video")


def _eg_video_audit(payload, status, resp, task=None, emit=True):
    """视频异步任务不走请求管道, 这里复用同一套路由审计纯函数。

    返回 (headers, resp)并把 ``enhanced_route`` 记进 task, 供后续
    ``GET /v1/videos/<id>`` 查询任务时继续带上「已改路由」标注。
    """
    d = EG_ROUTE.inspect(payload.get("model"), CFG.get("groups", []),
                         default_model=CFG.get("default_model"))
    resolved = None
    if isinstance(task, dict):
        resolved = task.get("model")
    if not resolved and isinstance(resp, dict):
        resolved = resp.get("model")
    result = EG_ROUTE.evaluate(d, resolved=resolved, status=status,
                               served_by=(task or {}).get("id")
                               if isinstance(task, dict) else None)
    headers = EG_ROUTE.headers_for(result)
    field = EG_ROUTE.body_field(result)
    if field and EG.cfg().route_audit_body() and isinstance(resp, dict):
        resp = dict(resp)
        resp["enhanced_route"] = field
    if isinstance(task, dict):
        task["_eg_route"] = field
        task["_eg_route_headers"] = headers
    if emit and EG.cfg().route_audit_events():
        if result.get("changed"):
            EG.BUS.publish("route.changed", component="video",
                           requested=result.get("requested_model"),
                           resolved=result.get("resolved_model"),
                           reason=result.get("reason"),
                           group=result.get("group"))
        elif result.get("state") == "unavailable":
            EG.BUS.publish("route.unavailable", component="video",
                           requested=result.get("requested_model"),
                           reason=result.get("reason"), status=status)
    return headers, resp


# ---------------------------------------------------------------- POST
@ROUTER.post("/v1/videos", "/videos", exact=True)
def _eg_video_submit(h, ctx):
    parsed = urllib.parse.urlparse(ctx["path"])
    payload = h._read_body()
    if not isinstance(payload, dict):
        payload = {}
    acfg = AP.load_cfg(CFG)

    # 兼容老习惯: mode=auto/sync/async 其实是想表达「投递模式」。视频的 mode 是
    # **生成模式**(text/keyframe/reference), 这种值进 normalize 会被兜底成 text,
    # 静默改掉调用方的出图方式 —— 识别出来转成 delivery 并从 payload 摘掉。
    legacy_delivery = None
    if not payload.get("delivery"):
        _m = str(payload.get("mode") or "").strip().lower()
        if _m in AP.DELIVERY_VALUES:
            legacy_delivery = _m
            payload = {k: v for k, v in payload.items() if k != "mode"}

    cb = AP.parse_request(payload,
                          allow_private=bool(acfg.get("allow_private_callback", True)),
                          video=True)
    if isinstance(cb, dict) and cb.get("error"):
        h._send(400, {"error": {"message": cb["error"], "type": "invalid_request_error"}})
        return
    # 控制字段一律剥掉（mode 不在清单里，它是生成模式，要留给 normalize）。
    # 同时把同步预算原值留一份 —— 没带回调地址时 parse_request 返回 None，
    # 预算只能从原始 payload 里取，否则 delivery=sync 会静默退化回默认值。
    raw_mss = payload.get("max_sync_seconds")
    raw_delivery = payload.get("delivery")
    payload = AP.strip_fields(payload, AP.VIDEO_CALLBACK_FIELDS)

    delivery = AP.normalize_delivery((cb or {}).get("mode") or legacy_delivery
                                     or raw_delivery,
                                     default=acfg.get("delivery_default") or "auto")
    # 同步预算: max_sync_seconds 优先, 其次老参数 wait; delivery=sync 没给就用配置默认
    q = urllib.parse.parse_qs(parsed.query)
    wait_raw = payload.get("wait", (q.get("wait") or [None])[0])
    try:
        wait = int(wait_raw) if wait_raw not in (None, "", False) else 0
    except Exception:
        wait = 0
    try:
        mss = int((cb or {}).get("max_sync_seconds") or raw_mss or 0)
    except Exception:
        mss = 0
    budget = mss or max(0, wait)
    if delivery == "sync" and not budget:
        budget = int(acfg.get("sync_budget_sec") or 45)
    if delivery == "async":
        budget = 0                       # async 明确不看 wait
    cap = int(acfg.get("sync_budget_cap_sec") or 300)
    if budget:
        budget = max(1, min(budget, cap, 900))

    # ---- 幂等: 同一 task_id 重复提交不重跑上游（同步超时后重试很常见）----
    cid = (cb or {}).get("task_id")
    sig = _payload_sig(payload)
    if cid:
        hit = _client_get(cid)
        prev = get_task(hit["task_id"]) if hit else None
        if prev:
            if hit.get("sig") and hit["sig"] != sig:
                h._send(409, {"error": {
                    "message": "task_id 已被另一个不同参数的请求占用: %s" % cid,
                    "type": "task_id_conflict",
                    "task_id": cid, "existing_id": prev.get("id")}})
                return
            if prev.get("status") in ("completed", "failed"):
                hdr, out = _eg_video_audit(payload, 200, public_task(prev), prev, emit=False)
                hdr = dict(hdr or {})
                hdr["X-EG-Idempotent-Replay"] = "1"
                h._send(200, out, headers=hdr)
                return
            hdr = {"Location": "/v1/videos/%s" % prev.get("id"),
                   "Retry-After": str(int(CFG.get("poll_interval_sec") or 15)),
                   "X-EG-Idempotent-Replay": "1"}
            h._send(202, _delivery_view(public_task(prev), prev, cb, delivery, budget),
                    headers=hdr)
            return

    status, resp, task = submit_video(payload)
    if cb and task and status in (200, 202):
        try:
            _update_task(task["id"], callback={"url": cb["url"], "token": cb["token"]},
                         client_task_id=cb.get("task_id"))
        except Exception as e:
            log("保存回调字段失败 task=%s: %s", task.get("id"), e)
        if cid:
            _client_remember(cid, task["id"], sig)
    headers, resp = _eg_video_audit(payload, status, resp, task)
    if status != 202:
        h._send(status, resp, headers=headers)
        return

    resp = _delivery_view(resp, task, cb, delivery, budget)
    if not task:
        h._send(202, resp, headers=headers)
        return

    if budget > 0:
        t = h._wait_task(task["id"], budget)
        if t and t.get("status") in ("completed", "failed"):
            hdr2, out = _eg_video_audit(payload, 200, public_task(t), t, emit=False)
            h._send(200, out, headers=hdr2)
            return
        # 等待超时: 202（不再是 200+processing）+ Location/Retry-After
        hdr = dict(headers or {})
        hdr["Location"] = "/v1/videos/%s" % task["id"]
        hdr["Retry-After"] = str(int(CFG.get("poll_interval_sec") or 15))
        h._send(202, _delivery_view(resp, t or task, cb, delivery, 0), headers=hdr)
        return

    h._send(202, resp, headers=headers)


@ROUTER.post("/v1/videos/long", exact=True)
def _eg_video_long_submit(h, ctx):
    payload = h._read_body()
    status, resp = video_long.handle_long(
        payload, submit_video, get_task, CFG, log)
    headers, resp = _eg_video_audit(payload, status, resp)
    h._send(status, resp, headers=headers)


# ---------------------------------------------------------------- GET
@ROUTER.get("/healthz", "/health", exact=True)
def _eg_video_health(h, ctx):
    h._send(200, EG.health_payload("video", ROUTER, {
        "service": "enhanced-video-gateway",
        "uptime_sec": int(time.time()) - START_TS,
    }))


@ROUTER.get("/v1/models", exact=True)
def _eg_video_models(h, ctx):
    h._send(200, models_payload())


@ROUTER.get("/status", exact=True)
def _eg_video_status(h, ctx):
    h._send(200, status_payload())


@ROUTER.get("/activity", exact=True)
def _eg_video_activity(h, ctx):
    h._send(200, ACT.snapshot() if ACT is not None else
            {"service": "enhanced-video-gateway", "running": [],
             "recent": [], "counters": {}})


@ROUTER.get("/v1/videos", exact=True)
def _eg_video_list(h, ctx):
    with TASKS_LOCK:
        data = []
        for t in TASKS.values():
            item = public_task(t)
            if t.get("_eg_route"):
                item["enhanced_route"] = t["_eg_route"]
            data.append(item)
    h._send(200, {"object": "list", "data": data})


@ROUTER.get("/v1/videos/*")
def _eg_video_task(h, ctx):
    parsed = urllib.parse.urlparse(ctx["path"])
    path = parsed.path.rstrip("/") or "/"
    tid = os.path.basename(path[len("/v1/videos/"):])
    q = urllib.parse.parse_qs(parsed.query)
    try:
        wait = int((q.get("wait") or ["0"])[0] or 0)
    except Exception:
        wait = 0
    t = get_task(tid)
    if not t:
        h._send(404, {"error": {"message": "任务不存在: %s" % tid}})
        return
    if wait > 0:
        t = h._wait_task(tid, wait)
    body = public_task(t)
    if t.get("_eg_route"):
        body["enhanced_route"] = t["_eg_route"]
    h._send(200, body, headers=t.get("_eg_route_headers") or {})


@ROUTER.get("/v1/tasks/*")
def _eg_video_task_alias(h, ctx):
    """与图片网关同形的兜底拉取口。先查异步回调库（有回调时才有记录），
    再回落到原生视频任务 —— 两个 id 都能查到，调用方不必关心走的是哪条路。"""
    path = urllib.parse.urlparse(ctx["path"]).path
    tid = urllib.parse.unquote(path[len("/v1/tasks/"):]).strip().strip("/")
    if not tid or "/" in tid:
        h._send(400, {"error": {"message": "task_id 非法"}})
        return
    rec = None
    try:
        rec = _async_rt()["store"].get(tid)
    except Exception:
        rec = None
    if rec:
        h._send(200, AP.public_task(rec, AP.load_cfg(CFG)))
        return
    t = get_task(tid)
    if not t:
        # 传的是调用方自己的 task_id（幂等键）时，靠提交时的索引换算成网关内部 id。
        # 没有这一步，任务在跑期间按 client_task_id 查会 404，断线的调用方拿不回任务。
        rec_idx = _client_get(tid)
        if rec_idx:
            t = get_task(rec_idx.get("task_id") or "")
    if t:
        out = public_task(t)
        out["task_id"] = t.get("client_task_id") or tid
        h._send(200, out, headers=t.get("_eg_route_headers") or {})
        return
    h._send(404, {"error": {"message": "任务不存在或已过期: %s" % tid}})


@ROUTER.get("/longvideo/*")
def _eg_video_long_file(h, ctx):
    path = urllib.parse.urlparse(ctx["path"]).path
    fname = os.path.basename(path[len("/longvideo/"):])
    long_dir = os.path.join(
        CFG.get("output_dir") or gw_core.path_of("outputs", "videos"),
        "longvideo")
    fpath = os.path.join(long_dir, fname)
    if os.path.isfile(fpath):
        with open(fpath, "rb") as f:
            h._send_bytes(200, f.read(), "video/mp4")
    else:
        h._send(404, {"error": {"message": "文件不存在"}})


@ROUTER.get("/files/*")
def _eg_video_file(h, ctx):
    path = urllib.parse.urlparse(ctx["path"]).path
    fname = os.path.basename(path[len("/files/"):])
    output_dir = CFG.get("output_dir") or gw_core.path_of("outputs", "videos")
    fpath = os.path.join(output_dir, fname)
    if os.path.isfile(fpath):
        with open(fpath, "rb") as f:
            h._send_bytes(200, f.read(), "video/mp4")
    else:
        h._send(404, {"error": {"message": "文件不存在"}})


@ROUTER.get("/v1/videos/long", exact=True)
def _eg_video_long_status(h, ctx):
    q = urllib.parse.parse_qs(urllib.parse.urlparse(ctx["path"]).query)
    jid = (q.get("job_id") or [None])[0]
    h._send(200, video_long.job_status(jid))


@ROUTER.post("/admin/settings")
def _eg_video_settings_post(h, ctx):
    """热更新: 控制面板保存配置后立即刷新内存配置。
    reload_config=true 时重载磁盘配置(组/成员/密钥), 密钥仍走 ENC 密文实时解密。
    """
    global CFG
    body = h._read_body() or {}
    reloaded = False
    if body.get("reload_config"):
        try:
            CFG = gw_core.load_config(CONFIG_PATH)
            EG.bootstrap_port("video", CFG)
            reloaded = True
        except Exception as e:
            h._send(500, {"ok": False, "component": "video",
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
    h._send(200, {"ok": True, "component": "video",
                  "updated": updated, "reloaded": reloaded})


@ROUTER.get("/admin/ref_limits", exact=True)
def _eg_video_ref_limits(h, ctx):
    """看一眼生效的参考上限与来源: 手工配置 / 撞错学到 / 无(不限)。"""
    members = []
    try:
        groups = (CFG.get("groups") or [])
    except Exception:
        groups = []
    learned = _learned_load(refresh=True)
    for g in groups:
        for m in (g.get("members") or []):
            mm = dict(m)
            mm["_group"] = g
            lim, srcs = _merged_limits(mm)
            members.append({"group": g.get("name"), "model": m.get("model"),
                            "limits": {k: v for k, v in lim.items() if v},
                            "sources": {k: v for k, v in srcs.items() if v != "none"},
                            "configured": bool(m.get("reference_limits")
                                               or g.get("reference_limits"))})
    h._send(200, {"ok": True, "component": "video",
                  "ttl_days": _learned_ttl_days(),
                  "learned_path": LEARNED_PATH,
                  "learned_entries": len(learned),
                  "learned": learned,
                  "members": members})


@ROUTER.post("/admin/ref_limits/clear", exact=True)
def _eg_video_ref_limits_clear(h, ctx):
    """清掉学到值(上游放宽后卡旧值时的出口)。带 group/model/kind 只清一条, 空 body 全清。"""
    body = h._read_body() or {}
    try:
        removed = _learned_clear(body.get("group") or "",
                                 body.get("model") or "",
                                 body.get("kind") or "")
    except Exception as e:
        h._send(500, {"ok": False, "component": "video", "error": "clear failed: %s" % e})
        return
    h._send(200, {"ok": True, "component": "video", "removed": removed})


@ROUTER.post("/admin/shutdown", exact=True)
def _eg_video_shutdown(h, ctx):
    """平滑停机 (2026-12-08): 不再领新任务, 等在飞的轮询/下载最多 drain_sec 秒再退出。
    面板点"停止"会先调这里, 失败才退回 taskkill。"""
    body = h._read_body() or {}
    try:
        drain = float(body.get("drain_sec") or CFG.get("stop_drain_sec", 45) or 45)
    except Exception:
        drain = 45.0
    with _INFLIGHT_LOCK:
        pending = len(_INFLIGHT)
    h._send(200, {"ok": True, "component": "video", "draining": True,
                  "drain_sec": drain, "inflight": pending})
    STOP_EVENT.set()

    def _later():
        ok = _drain_wait(drain)
        log("平滑停机: 在飞 %d 个, %s; 退出", pending,
            "已全部完成" if ok else "超时未完成, 保留 processing 下次续跑")
        srv = _SRV.get("srv")
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass

    threading.Thread(target=_later, name="stop-drain", daemon=True).start()


@ROUTER.get("/admin/routes", exact=True)
def _eg_video_routes(h, ctx):
    h._send(200, {"service": "enhanced-video-gateway", "routes": ROUTER.table()})


@ROUTER.get("/admin/enhanced", exact=True)
def _eg_video_enhanced(h, ctx):
    h._send(200, {
        "core_version": EG.__version__,
        "ports": EG.cfg().resolve_all_ports(),
        "events": EG.BUS.counters(),
        "recent_events": EG.BUS.history(30),
        "route_audit": EG.cfg().route_audit_cfg(),
        "recent_route_changes": EG_ROUTE.recent(20),
    })


@ROUTER.get("/", exact=True)
def _eg_video_root(h, ctx):
    h._send(200, {
        "service": "enhanced-video-gateway",
        "endpoints": ["GET /healthz", "GET /v1/models", "GET /status",
                      "GET /activity", "POST /v1/videos", "GET /v1/videos",
                      "GET /v1/videos/<id>?wait=<sec>",
                      "POST /v1/videos/long", "GET /v1/videos/long?job_id=<id>",
                      "GET /files/<name>", "GET /longvideo/<name>",
                      "GET /admin/routes"],
    })


if __name__ == "__main__":
    main()
