#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
free-llm-gateway
================
把多组「免费 LLM 端点」池化成一个 OpenAI 兼容网关。

- WorkBuddy 只配 1 个自定义模型指向 127.0.0.1:8797/v1
- 网关内部持有 Requesty(13 免费模型, 共享 200/天) + Agnes + Kilo 等成员
- 某成员 429/5xx/网络错 → 冷却 → 自动切下一个, 重放同一请求(会话历史完整携带, 进度不中断)
- 全部耗尽 → 立即返回 429 (含详情), 由用户手动切付费模型

零第三方依赖: 纯标准库 (http.server + urllib + json + threading)。
密钥来源:
  - Requesty -> 环境变量 REQUESTY_API_KEY
  - Agnes    -> 环境变量 AGNES_API_KEY  (或从 models.json 兜底)
  - Kilo     -> 运行时从 models.json 自动读取 (避免把 key 挪来挪去)
"""

import json
import os
import sys
import re
import time
import logging
import threading
import datetime
import urllib.request
import urllib.error
import socket
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from concurrent.futures import ThreadPoolExecutor, as_completed

# ---- 公共模块目录 (gateways/shared): crypto_dpapi / novai_quota ----
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
_SHARED_DIR = os.path.abspath(os.path.join(BASE_DIR, "..", "shared"))
if _SHARED_DIR not in sys.path:
    sys.path.insert(0, _SHARED_DIR)

# 导入凭证池与加密模块
import crypto_dpapi

# ---- 跨网关每日免费额度 (NovAI + FreeTheAI) ----
# novai_quota.py 位于 ../shared/, 三个网关共同引用同一份计数器.
_NOVAI_DIR = _SHARED_DIR
import novai_quota as QUOTA
import out_budget as OUTBUDGET   # P6: 输出预算观测库（取不到上游上限时靠运行时学习）
import capability_route as CAPROUTE  # P14: 按输出需求自动选模型（auto 别名 / 点名降级）
import continuation as CONT  # P15: 长输出续写拼接（X-EG-Long-Output）
import need_estimate as NEED_EST  # P16: 按调用方内容预估 need（仅用于选模型，不改上游）
import need_estimate as NEED_EST  # P16: 按调用方内容预估合理 need（只用于选模型/预筛）
import host_guard  # 主备域名守卫 (agnes 主域名被阻断时自动切备用)

# ---- 活动追踪: 供控制面板实时查看「正在处理什么 / 每一步发生了什么」----
try:
    import activity as _activity_mod
    ACT = _activity_mod.ActivityLog(service="llm")
except Exception:                      # 追踪失败绝不能影响网关本体
    _activity_mod = None
    ACT = None

# 无条件加载 gw_core: 其导入时会应用「出站直连」代理策略 (提速关键),
# 不受 activity 追踪是否可用影响。仅在 ACT 可用时绑定活动追踪。
try:
    import gw_core
    if ACT is not None:
        gw_core.bind_activity(ACT)
except Exception:
    pass

# 每日额度账本: 只记事件, 写盘是缓冲的; 面板据此画 7 天热力格。
# 导入失败不能让网关起不来 —— 账本纯属观测, 丢观测也不能丢服务。
try:
    import quota_ledger
except Exception:
    quota_ledger = None

# ---- 每日免费额度的「预扣 / 退回」----
# 请求进来时先 reserve 一次防并发超发, 但请求最终失败(4xx/5xx/断连)时要把这次
# 预扣退回去, 否则一次失败就白吃 10 次/天 里的 1 次。记在 thread-local 上,
# 一条 HTTP 请求就是一个线程, 收尾时按最终响应码结算。
_REQ_CHARGES = threading.local()


def _charge_note(bucket):
    try:
        lst = getattr(_REQ_CHARGES, "buckets", None)
        if lst is None:
            lst = []
            _REQ_CHARGES.buckets = lst
        if bucket not in lst:
            lst.append(bucket)
    except Exception:
        pass


def _settle_req_charges(handler):
    """请求收尾: 没拿到 2xx 就把本请求预扣的额度退回。永不抛异常。"""
    try:
        status = getattr(handler, "_eg_status_first", None)
        ok = bool(status and 200 <= int(status) < 300)
        buckets = getattr(_REQ_CHARGES, "buckets", None) or []
        if not ok:
            for b in buckets:
                QUOTA.release(b, 1)
                if LOG:
                    LOG.info("quota release: %s 预扣已退回 (请求未成功, HTTP %s)",
                             b, status)
        _REQ_CHARGES.buckets = []
    except Exception as e:
        if LOG:
            LOG.warning("quota settle failed: %r", e)


def _novai_try_charge(mk, attempts_log, flag):
    """文本/图片共享桶. 返回 True=放行(并记账一次); False=额度用尽(已记 attempts_log)."""
    if flag[0]:
        return True
    ok, msg, used, limit = QUOTA.reserve("text_image")
    if not ok:
        attempts_log.append((mk, "novai daily quota", msg))
        if LOG:
            LOG.warning("NovAI text_image 每日额度用尽 (%d/%d), 跳过 novai 组", used, limit)
        CD.set(mk, 1800, "novai daily quota exhausted")
        return False
    flag[0] = True
    _charge_note("text_image")
    return True

def _freetheai_try_charge(mk, attempts_log, flag):
    """FreeTheAI 桶 (每天 50 次). 返回 True=放行(并记账一次); False=额度用尽."""
    if flag[0]:
        return True
    ok, msg, used, limit = QUOTA.reserve("freetheai")
    if not ok:
        attempts_log.append((mk, "freetheai daily quota", msg))
        if LOG:
            LOG.warning("FreeTheAI 每日额度用尽 (%d/%d), 跳过 freetheai 组", used, limit)
        CD.set(mk, 1800, "freetheai daily quota exhausted")
        return False
    flag[0] = True
    _charge_note("freetheai")
    return True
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
        "budget_sec": int(override.get("budget_sec") or base.get("budget_sec") or 60),
        "max_retries": int(override.get("max_retries") or base.get("max_retries") or 2),
        "interval": float(override.get("interval") or base.get("interval") or 5),
    }


def update_retry_config_for_group(group_name, enabled, budget_sec, max_retries, interval):
    """被 /admin/settings 调用, 更新内存中的内部重试配置 (运行时立即生效)。"""
    with _RETRY_LOCK:
        if enabled:
            _RETRY_CFGS[group_name] = {
                "enabled": True,
                "budget_sec": int(budget_sec or 60),
                "max_retries": int(max_retries or 2),
                "interval": float(interval or 5),
            }
        else:
            _RETRY_CFGS[group_name] = {"enabled": False}   # 哨兵: 显式关闭




def _post_success_cooldown(g, mk):
    """用过后按模型级窗口冷却 (UnoRouter 等按模型限速的免费池).

    文本 1 次/分钟 -> 冷却 60s; 图片 1 张/60 分钟 -> 冷却 3600s.
    网关主循环遇到冷却中的成员会跳过并自动换下一个可用模型, 从而实现"按模型轮换".
    未配置 post_success_cooldown_sec 的组 (novai/freetheai/requesty 等) -> no-op.
    """
    psc = g.get("post_success_cooldown_sec")
    if psc:
        CD.set(mk, int(psc), "post-success window (per-model free limit)")

# PyInstaller-safe: when frozen (double-clicked .exe), locate runtime files
# (gateway-config.json / env.local.bat) next to the exe, NOT in the temp
# _MEI extraction dir. If they aren't next to the exe, fall back to the dir
# the process was started from (the launcher .bat cd's here first).
def _resolve_base_dir():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        cands += [exe_dir, os.path.dirname(exe_dir), os.getcwd()]
    else:
        cands += [here, os.getcwd()]
    # 兜底：尝试当前目录和上级目录（适配不同启动方式）
    cands.append(here)
    for c in cands:
        if c and os.path.exists(os.path.join(c, "gateway-config.json")):
            return c
    return cands[0] if cands else here

BASE_DIR = _resolve_base_dir()
CONFIG_PATH = os.path.join(BASE_DIR, "gateway-config.json")
PID_PATH    = os.path.join(BASE_DIR, "gateway.pid")   # 单实例守护用

# ---------------------------------------------------------------- Enhanced core
# 分层骨架 (../core): 统一配置/端口解析 / 路由注册表 / 协议适配 / 缓存 / Fusion / 事件总线。
# 业务内核 (_handle_chat_raw 等) 保持原样, 增强能力以可插拔管道挂入。
# `import core` 需要把「项目根目录」(含 core/ 包的那层) 放进 sys.path,
# 而不是把 core/ 目录本身放进去。
_EG_ROOT = os.path.abspath(os.path.join(BASE_DIR, ".."))
if not os.path.isdir(os.path.join(_EG_ROOT, "core")):
    _EG_ROOT = os.getcwd()
if _EG_ROOT not in sys.path:
    sys.path.insert(0, _EG_ROOT)
import core as EG
from core import routing as EG_ROUTE
from core.router import Router
from core.middleware import RequestContext, get_pipeline
from core.cache import get_cache
from core import protocols as EG_PROTO
from core import harnesses as EG_HARNESS

# ---------------------------------------------------------------- logging
def _init_log():
    # 统一走 gw_core.init_log: 按大小轮转 + 密钥打码 (URL query / Authorization / sk- 前缀)。
    log_path = CFG.get("log_path", os.path.join(BASE_DIR, "gateway.log"))
    return gw_core.init_log("gateway", log_path)

LOG = None

# ---------------------------------------------------------------- config
CFG = {}
def load_config():
    global CFG
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        CFG = json.load(f)
    # Enhanced: 端口可配置化 (环境变量 > config/enhanced-config.json > 内置默认)。
    # 写回 CFG 后, 代码里所有 CFG["listen"]["port"] 引用都指向同一端口。
    try:
        EG.bootstrap_port("llm", CFG)
    except Exception as e:
        print("[enhanced] port bootstrap skipped: %r" % (e,))

# ------------------------------------------------- key resolution helpers
def _kilo_key_from_models_json():
    """Kilo key 直接从 models.json 运行时读取, 不让用户在网关里再存一份."""
    p = os.path.expandvars(CFG.get("models_json_path") or "")
    if not p or not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        for e in data:
            if "api.kilo.ai" in e.get("url", ""):
                return e.get("apiKey")
    except Exception as ex:
        if LOG:
            LOG.warning("kilo key from models.json failed: %s", ex)
    return None

def _agnes_key_fallback():
    """Agnes key 环境变量缺失时, 从 models.json 里 agnes 条目兜底."""
    p = os.path.expandvars(CFG.get("models_json_path") or "")
    if not p or not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        best = None
        for e in data:
            if "apihub.agnes-ai.com" in e.get("url", ""):
                best = e.get("apiKey")
        return best
    except Exception:
        return None

def _requesty_key_from_local_file():
    """Requesty key 兜底: 优先 exe 同目录 / 当前目录的 env.local.bat (不依赖 bat 注入,
    避免 setlocal+start 隔离环境变量的坑). 找几个候选路径挨个试."""
    cands = CFG.get("requesty_key_file_cands", None)
    if cands is None:
        cands = [
            os.path.join(BASE_DIR, "env.local.bat"),
            os.path.join(BASE_DIR, "..", "shared", "env.local.bat"),   # 三网关共用
            os.path.join(os.getcwd(), "env.local.bat"),
        ]
    for cand in cands:
        if not cand or not os.path.exists(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            m = re.search(r"REQUESTY_API_KEY=([^\r\n]+)", txt)
            if m and m.group(1).strip():
                if LOG:
                    LOG.info("requesty key loaded from %s", cand)
                return m.group(1).strip()
        except Exception as ex:
            if LOG:
                LOG.warning("requesty key from file %s failed: %s", cand, ex)
    return None

def _env_local_value(env_name):
    """从 env.local.bat 直接读取某个变量的值 (兜底, 避免没走 启动网关.bat 时 env: 前缀解析成空串)."""
    cands = CFG.get("requesty_key_file_cands", None)
    if cands is None:
        cands = [
            os.path.join(BASE_DIR, "env.local.bat"),
            os.path.join(BASE_DIR, "..", "shared", "env.local.bat"),   # 三网关共用
            os.path.join(os.getcwd(), "env.local.bat"),
        ]
    for cand in cands:
        if not cand or not os.path.exists(cand):
            continue
        try:
            with open(cand, "r", encoding="utf-8", errors="ignore") as f:
                txt = f.read()
            m = re.search(r"%s=([^\r\n]+)" % re.escape(env_name), txt)
            if m and m.group(1).strip():
                return m.group(1).strip()
        except Exception:
            pass
    return None

def resolve_key(group):
    """返回某组的 Bearer key (向后兼容单 key 模式)."""
    env = group.get("api_key_env", "")
    if env:
        v = os.environ.get(env)
        if v:
            return v
    if group.get("name") == "kilo":
        return _kilo_key_from_models_json()
    if group.get("name") == "agnes":
        return _agnes_key_fallback()
    if group.get("name") == "requesty":
        return _requesty_key_from_local_file()
    return None


def _first_credential_key(group):
    """取该组第一个可用凭证的明文 key (凭证池优先, 回退组级 resolve_key()).

    为什么需要它:
      fetch_upstream_models()/_probe_member() 原先直接调 resolve_key(group),
      而后者只认旧字段 api_key_env 和 kilo/agnes/requesty 三个特例,
      对 dashscope/modelscope 等新组一律返回 None -> 拉清单时没带
      Authorization -> 上游 401 -> 自动同步静默失效。
      实际 chat 请求走的是 build_credential_list(能正确解析 env:XXX),
      所以这里必须与之对齐。
    """
    try:
        creds = build_credential_list(group)
        for _cid, val, _fb in creds:
            if val:
                return val
        # 免密钥组(如 pollinations 的 anon 通道): 凭证存在但值为空串。
        # 这里必须返回 "" 而不是 None —— None 表示"这把 key 拿不到/没有凭证",
        # 会让探测与自动同步把免密钥组误判成 NOKEY 跳过。
        if creds:
            return ""
    except Exception:
        pass
    return resolve_key(group)


def build_credential_list(group):
    """
    构建凭证列表 (凭证池机制).
    优先从 group.credentials 读取, 回退到 resolve_key().

    Returns:
        List of tuples: [(key_id, key_value, fallback_to_next_model), ...]
        每个 tuple:
          - key_id: 凭证 ID (如 "main", "k0")
          - key_value: 解析后的明文 key
          - fallback_to_next_model: 该 key 耗尽时是否允许切到下一模型
    """
    creds = group.get("credentials")
    if not creds:
        # 回退到单 key 模式
        key = resolve_key(group)
        if key:
            return [("legacy", key, False)]
        return []

    result = []
    for c in sorted(creds, key=lambda x: x.get("order", 0)):
        if not c.get("enabled", True):
            continue
        cid = c.get("id", f"k{len(result)}")
        raw = c.get("value", "")
        fallback = bool(c.get("fallback_to_next_model", False))
        
        # 解析凭证值 (支持 ENC[...]/env:XXX/明文/空串)
        # 注意: 空串表示免密钥通道 (如 OVHCloud), 不应被过滤
        key_val = crypto_dpapi.resolve_credential_value(raw)
        if key_val is None:
            # 解密失败 / 明文无效等 -> 尝试组级 resolve_key() 与 env.local.bat 兜底
            fallback_key = resolve_key(group)
            if fallback_key:
                key_val = fallback_key
            elif raw.startswith("env:"):
                ev = _env_local_value(raw[4:])
                if ev:
                    key_val = ev
            if key_val is None:
                if LOG:
                    LOG.warning("组 %s 凭证 %s 解析失败 (无效密文/环境变量缺失)",
                               group.get("name"), cid)
        elif key_val == "" and raw.startswith("env:"):
            # env 变量未注入 (如没走 启动网关.bat) -> 直接读 env.local.bat 兜底
            ev = _env_local_value(raw[4:])
            if ev:
                key_val = ev
        if key_val is not None:  # 允许空串 (免密钥)
            result.append((cid, key_val, fallback))
    
    return result


def member_key(group_name, model, key_id=None):
    """
    生成冷却键. 凭证池模式下包含 key_id, 单 key 模式保持原样.
    """
    if key_id and key_id != "legacy":
        return f"{group_name}::{model}::{key_id}"
    return f"{group_name}::{model}"

# ---------------------------------------------------------------- state
def utc_day():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")

class UsageState:
    """Requesty 组 200/天 全局限额计数, 持久化到 usage-state.json."""
    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.day = utc_day()
        self.count = 0
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                d = json.load(f)
            if d.get("day") == self.day:
                self.count = int(d.get("count", 0))
            else:
                self.count = 0
        except Exception:
            self.count = 0

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump({"day": self.day, "count": self.count}, f)
        except Exception:
            pass

    def record(self):
        with self.lock:
            now = utc_day()
            if now != self.day:
                self.day = now
                self.count = 0
            self.count += 1
            self._save()
            return self.count

    def remaining(self, limit):
        with self.lock:
            now = utc_day()
            if now != self.day:
                return limit
            return max(0, limit - self.count)

USG = None

# ---------------------------------------------------------------- cooldown registry
class Cooldown:
    def __init__(self):
        self.lock = threading.Lock()
        self.until = {}      # key -> monotonic 时间戳
        self.reason = {}

    def set(self, key, seconds, why):
        with self.lock:
            self.until[key] = time.monotonic() + seconds
            self.reason[key] = why

    def available(self, key):
        with self.lock:
            t = self.until.get(key)
            if t is None:
                return True
            return time.monotonic() >= t

    def earliest(self, keys):
        with self.lock:
            best = None
            for k in keys:
                t = self.until.get(k)
                if t is None:
                    continue
                if best is None or t < best[1]:
                    best = (k, t)
            return best

CD = Cooldown()

# ---------------------------------------------------------------- per-key statistics
class KeyStats:
    """每个 key 的调用统计 + 自动失效检测. 持久化到 key-stats.json."""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.stats = {}  # mk -> {total, success, rate_limited, auth_error, ...}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.stats = json.load(f)
        except Exception:
            self.stats = {}

    def _save(self):
        try:
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.stats, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, self.path)
        except Exception:
            pass

    def record_success(self, mk):
        with self.lock:
            s = self.stats.get(mk) or {}
            s["total_requests"] = s.get("total_requests", 0) + 1
            s["success"] = s.get("success", 0) + 1
            s["consecutive_failures"] = 0
            s["last_success"] = time.time()
            if "last_failure" in s:
                s.pop("last_failure")
            self.stats[mk] = s
            self._save()

    def record_failure(self, mk, reason):
        with self.lock:
            s = self.stats.get(mk) or {}
            s["total_requests"] = s.get("total_requests", 0) + 1
            s["consecutive_failures"] = s.get("consecutive_failures", 0) + 1
            s[f"_{reason}"] = s.get(f"_{reason}", 0) + 1  # e.g., _rate_limited
            s["last_failure"] = time.time()
            if "last_success" in s:
                s.pop("last_success")
            self.stats[mk] = s
            self._save()

    def get_consecutive_failures(self, mk):
        with self.lock:
            s = self.stats.get(mk) or {}
            return s.get("consecutive_failures", 0)

    def mark_invalid(self, mk, reason):
        with self.lock:
            s = self.stats.get(mk) or {}
            s["status"] = "invalid"
            s["invalid_reason"] = reason
            s["invalid_at"] = time.time()
            self.stats[mk] = s
            self._save()

    def is_invalid(self, mk):
        with self.lock:
            s = self.stats.get(mk) or {}
            return s.get("status") == "invalid"

    def get_health_score(self, mk):
        """计算健康分 0-100. 基于成功率 + 近期失败."""
        with self.lock:
            s = self.stats.get(mk) or {}
            total = s.get("total_requests", 0)
            success = s.get("success", 0)
            consec_fail = s.get("consecutive_failures", 0)
            if total == 0:
                return 100  # 无记录视为健康
            success_rate = success / total * 100
            # 连续失败扣分 (每次 -10)
            penalty = min(consec_fail * 10, 50)
            # 低成功率扣分
            rate_penalty = max(0, (100 - success_rate) * 0.5)
            score = success_rate - penalty - rate_penalty
            return max(0, min(100, int(score)))

    def get_all(self):
        with self.lock:
            return dict(self.stats)

KEY_STATS = None  # initialized in main()

# 组级并发闸门。历史上这里有两套: _group_lock(流式用的 Lock) 与 _group_semaphore(非流式,
# 认 rate_limit.max_concurrency)。结果 max_concurrency 只在非流式生效, 同一个组在流式下
# 永远串行 —— 配了并发也没用, 而且两套锁各排各的队, 实际并发是 1 + n。
# 2026-12-06: 合并成同一把: 没配 max_concurrency 的组仍是 Lock(串行, 与历史一致),
# 配了就按该值放开。
GROUP_LOCKS = {}   # 兼容旧名; 真正的闸门在 _GROUP_SEM

def _group_lock(gname):
    return _group_semaphore(gname)

# ---- 组级限速 / 并发 / 超时 / 请求改写 (仅对配置了相应字段的组生效, 如 amd) ----
# 未配置的组: 超时回退全局, 并发保持历史串行(Lock)行为, 速率不限速。
GROUP_RL = {}                  # gname -> {"tokens":float, "ts":float, "rpm":int}
GROUP_RL_LOCK = threading.Lock()
_GROUP_SEM = {}                # gname -> Semaphore/Lock (按 max_concurrency 决定)

def _group_cfg(gname):
    for g in CFG.get("groups", []):
        if g.get("name") == gname:
            return g
    return {}

def _group_semaphore(gname):
    """并发信号量: 配置了 rate_limit.max_concurrency>1 的组放宽到该值(如 amd=8);
       其余组保持历史串行(Lock)行为。"""
    if gname not in _GROUP_SEM:
        g = _group_cfg(gname)
        mc = int((g.get("rate_limit") or {}).get("max_concurrency", 0) or 0)
        _GROUP_SEM[gname] = threading.Semaphore(mc) if mc > 1 else threading.Lock()
    return _GROUP_SEM[gname]

def _group_timeout(g):
    return int(g.get("request_timeout_sec", CFG.get("request_timeout_sec", 60)))


SAT_KEY_SUFFIX = "::*::*"


def _sat_key(gname):
    """组级饱和的冷却键。不是成员键(成员键是 组::模型::key), 不参与路由和统计,
    只用来让后续请求整组跳过。"""
    return "%s%s" % (gname, SAT_KEY_SUFFIX)


def _sat_ttl_sec(retry_after):
    """组级饱和要冷却多久: 取上游 Retry-After, 再按 saturation_cooldown_max_sec 封顶(默认 30 分钟)。

    为什么组级必须比成员级更短: 一个成员的头(可能来自一条坏 key)不能代表同组另外
    十几个成员都没额度。成员按 24h 封顶慢慢等, 整组只停 30 分钟再看一次。
    """
    try:
        cap = int(CFG.get("saturation_cooldown_max_sec", 1800) or 1800)
    except (TypeError, ValueError):
        cap = 1800
    try:
        sec = int(retry_after or 0)
    except (TypeError, ValueError):
        sec = 0
    return max(1, min(sec, max(1, cap)))


def _mark_saturation(g, retry_after, saturated_groups):
    """上游明确要求等很久时, 把整组标记为「饱和」。

    UnoRouter 这类池子会把"每账号每 30 分钟 1 次"写在 429 的 body 里。以前只有
    成员级冷却, 于是 fallback 链会在同一次请求里继续试该组其它 176 个模型, 每个都
    撞一次同样的墙, 直到 180s 总时限耗尽(实测 30 次尝试)。
    这里只在「组内单凭证」时升级为组级: 多凭证意味着多账号, 兄弟 key 可能还有额度,
    不能一起打死。

    2026-12-06: 除了本请求内跳过, 还把组饱和写进冷却表, 让**后续请求**也直接跳过。
    之前只在内存 set 里, 跨请求完全无效 —— 下一个请求照样从组头开始一个个撞。
    """
    try:
        thr = int(CFG.get("saturation_retry_after_sec", 300) or 300)
    except (TypeError, ValueError):
        thr = 300
    if int(retry_after or 0) < thr:
        return False
    try:
        if len(build_credential_list(g)) > 1:
            return False
    except Exception:
        return False
    saturated_groups.add(g["name"])
    ttl = _sat_ttl_sec(retry_after)
    CD.set(_sat_key(g["name"]), ttl,
           "group-saturated (upstream Retry-After=%ss)" % int(retry_after or 0))
    if quota_ledger:
        quota_ledger.bump("sat", g["name"])
    if LOG:
        LOG.info("group-saturated %s (Retry-After %ds) -> skip rest of group, "
                 "group cooled %ds for later requests", g["name"], retry_after, ttl)
    return True

def _pool_retry_after_sec(cands, default=30, cap=900):
    """池子全冷时估算"最早有成员恢复"还有多少秒, 用于 Retry-After 响应头。

    客户端 (Claude Code / Cline / WorkBuddy) 只认这个头; 没有头它们会立刻重试,
    每次重试又走一遍候选链, 把拥塞放大一圈。cap 取 15 分钟: 再长客户端会直接判定
    任务失败, 不如让它 15 分钟后带着新的池子状态再试一次。
    """
    try:
        keys = [member_key((m.get("_group") or {}).get("name", ""),
                           m.get("model"), m.get("_key_id"))
                for m in (cands or [])]
        # 组级饱和也要算进来: 整组被冷却时成员键都还没到期, 但组键有明确恢复时间,
        # 不带上的话客户端只会拿到默认 30s, 醒来发现还是全冷。
        for m in (cands or []):
            _gn = (m.get("_group") or {}).get("name")
            if _gn:
                keys.append(_sat_key(_gn))
        e = CD.earliest(keys)
        if e:
            return max(1, min(int(cap), int(e[1] - time.monotonic()) + 1))
    except Exception:
        pass
    return max(1, int(default))


def _group_rpm_acquire(gname):
    """组级令牌桶限速. 返回 (ok, retry_after_sec). 未配置 rpm(=0) 默认放行。
       用于把上游账号级/单 key 限额(如 amd 20 次/分)变成网关主动 429, 避免白撞。

       rate_limit_defaults.enabled=true 时, 没配 rpm 的组按公式给保守默认:
       base_rpm + per_member_rpm * 活跃成员数 (避免免费组被反复打触发限流)。
    """
    g = _group_cfg(gname)
    rpm = int((g.get("rate_limit") or {}).get("rpm", 0) or 0)
    if rpm <= 0:
        defaults = CFG.get("rate_limit_defaults") or {}
        if defaults.get("enabled"):
            members = len(g.get("members", [])) or 1
            rpm = int(defaults.get("base_rpm", 10)) + int(defaults.get("per_member_rpm", 2)) * members
    if rpm <= 0:
        return True, 0
    now = time.time()
    st = GROUP_RL.get(gname)
    if st is None:
        st = {"tokens": float(rpm), "ts": now, "rpm": rpm}
        GROUP_RL[gname] = st
    with GROUP_RL_LOCK:
        elapsed = now - st["ts"]
        st["tokens"] = min(float(rpm), st["tokens"] + elapsed * rpm / 60.0)
        st["ts"] = now
        if st["tokens"] >= 1.0:
            st["tokens"] -= 1.0
            return True, 0
        need = 1.0 - st["tokens"]
        wait = int(need * 60.0 / rpm) + 1
        return False, max(1, wait)

# 推理档位排序: 仅保留 <= max_reasoning_effort 的安全档
# (AMD 组内档位不通用, 交集仅 low/medium; high/xhigh 会让部分模型 400/422)
_REASON_ORDER = {"none": 0, "low": 1, "medium": 2, "high": 3, "xhigh": 4,
                 "extreme": 5, "max": 5}

# ------------------------------------------------- local context fit (小窗口模型)
# 本地 llama-server 的可用窗口很小 (6GB 卡: 4k~32k), 而 WorkBuddy 单次请求动辄带
# 30k+ 的 system prompt + 工具定义, 直接转发会被 llama.cpp 以
# 400 "request (N tokens) exceeds the available context size" 拒绝。
# 组上配 max_prompt_tokens 后, 网关在转发前按预算逐级裁剪, 保证请求一定能进窗口。

def _est_tok(s):
    """粗估 token: CJK 约 1 token/字, 其他约 3.6 字符/token (与 estimate_tokens 同口径)。"""
    if not s:
        return 0
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    return int(cjk + (len(s) - cjk) * 0.28) + 1


def _msg_text(m):
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        out = []
        for p in c:
            if isinstance(p, dict) and isinstance(p.get("text"), str):
                out.append(p["text"])
        return "".join(out)
    return ""


def _payload_input_tokens(payload):
    """只算输入: messages + tools (不含 max_tokens 输出预算)。"""
    n = 2
    for m in (payload.get("messages") or []):
        if isinstance(m, dict):
            n += _est_tok(_msg_text(m)) + 6
    tools = payload.get("tools")
    if tools:
        try:
            n += _est_tok(json.dumps(tools, ensure_ascii=False))
        except Exception:
            pass
    return n


def _truncate_text(s, limit):
    """把字符串截到约 limit token: 按当前字符/token 密度反推字符预算, 头 60% 尾 35%。"""
    cur = _est_tok(s)
    if cur <= limit or not s:
        return s
    budget = int(len(s) * float(limit) / max(cur, 1) * 0.92)
    head = int(budget * 0.6)
    tail = int(budget * 0.35)
    return s[:head] + "\n...[content truncated]...\n" + (s[-tail:] if tail else "")


def _slim_schema(o):
    """递归截短 JSON schema 里的说明文字 (工具定义往往是上下文最大的一块)。"""
    if isinstance(o, dict):
        out = {}
        for k, v in o.items():
            if isinstance(v, str) and k in ("description", "title"):
                out[k] = v[:100]
            else:
                out[k] = _slim_schema(v)
        return out
    if isinstance(o, list):
        return [_slim_schema(x) for x in o]
    return o


def _fit_local_payload(payload, limit, agent=False):
    """把请求压到 limit (输入 token 预算) 以内, 就地修改 payload。

    逐级降级, 每次都重新估算, 一旦进入预算立即停止:
      1 tools-slim  工具 description / title 截到 100 字符
      2 tools-drop  整块丢弃 tools / tool_choice (模型退化为纯文本对话)
      3 system-trunc system 截到预算的 35% (至少 600 token)
      4 hist-N      历史消息只留最后 N 条 (6 -> 4 -> 2)
      5 msg-trunc   单条超长消息按预算切片
    返回命中的策略名列表, 供日志记录。
    """
    info = []
    if not limit or limit <= 0:
        return info
    # 输出预算也必须落在窗口内: prompt 装下了但 max_tokens 太大会同样 400
    _cap = max(256, int(limit * 0.6))
    for _k in ("max_tokens", "max_completion_tokens"):
        _mt = payload.get(_k)
        if isinstance(_mt, int) and _mt > _cap:
            payload[_k] = _cap
            info.append("cap-" + _k)
    if _payload_input_tokens(payload) <= limit:
        return info

    if payload.get("tools"):
        payload["tools"] = _slim_schema(payload["tools"])
        info.append("tools-slim")
        if _payload_input_tokens(payload) > limit:
            if agent:
                # 编码 agent 的工具是唯一动作通道: 静默丢掉 tools, 模型会"看起来
                # 只是不调工具", 客户端等一个永远不会来的 tool_use。明确报错更好。
                info.append("tools-required")
                return info
            payload.pop("tools", None)
            payload.pop("tool_choice", None)
            payload.pop("parallel_tool_calls", None)
            info.append("tools-drop")

    msgs = payload.get("messages") or []
    if _payload_input_tokens(payload) > limit:
        # tools 已丢弃时, system 是唯一保留指令的地方, 给 35% 预算 (至少 600 token)
        cap = max(600, int(limit * 0.35))
        for m in msgs:
            if isinstance(m, dict) and m.get("role") in ("system", "developer") \
                    and isinstance(m.get("content"), str):
                m["content"] = _truncate_text(m["content"], cap)
        info.append("system-trunc")

    keep = 6
    while _payload_input_tokens(payload) > limit and keep >= 2:
        sys_msgs = [m for m in msgs if isinstance(m, dict) and m.get("role") in ("system", "developer")]
        rest = [m for m in msgs if isinstance(m, dict) and m.get("role") not in ("system", "developer")]
        if len(rest) > keep:
            payload["messages"] = sys_msgs + rest[-keep:]
            msgs = payload["messages"]
            info.append("hist-%d" % keep)
        keep -= 2

    if _payload_input_tokens(payload) > limit:
        cap = max(400, int(limit * 0.6))
        for m in msgs:
            if isinstance(m, dict) and isinstance(m.get("content"), str):
                m["content"] = _truncate_text(m["content"], cap)
        info.append("msg-trunc")

    return info


def _apply_group_transforms(g, payload):
    """按组配置改写转发体 (就地修改 payload 的副本, 不影响原始请求):
       A5 max_prompt_tokens: 本地小窗口模型 —— 超预算就先裁剪再转发 (见 _fit_local_payload)。
       A4 normalize_system: developer 角色->system; 多条 system 合并到首位(index 0)。
       A3 max_reasoning_effort: 超标档位(>max)钳到 max, 绝不主动添加 reasoning_effort。
       返回是否做了修改。"""
    changed = False
    _limit = int(g.get("max_prompt_tokens") or 0)
    if _limit > 0:
        _before = _payload_input_tokens(payload)
        _acts = _fit_local_payload(payload, _limit)
        if _acts:
            changed = True
            if LOG:
                LOG.info("CTX_FIT %s %d->%d tokens (limit %d, %s)",
                         g.get("name"), _before, _payload_input_tokens(payload),
                         _limit, ",".join(_acts))
    if g.get("normalize_system"):
        msgs = payload.get("messages")
        if isinstance(msgs, list) and msgs:
            out, sys_texts = [], []
            for m in msgs:
                if isinstance(m, dict) and m.get("role") in ("system", "developer"):
                    c = m.get("content")
                    if isinstance(c, str):
                        sys_texts.append(c)        # 文本系统消息先收集, 稍后合并到首位
                        continue
                    out.append({"role": "system", "content": c})  # 非文本(多模态)保留结构
                    continue
                out.append(m)
            if sys_texts:
                out.insert(0, {"role": "system", "content": "\n\n".join(sys_texts)})
                changed = True
            payload["messages"] = out
    max_re = g.get("max_reasoning_effort")
    if max_re and isinstance(payload.get("reasoning_effort"), str):
        cur = payload["reasoning_effort"].lower()
        cap = str(max_re).lower()
        if cur in _REASON_ORDER and cap in _REASON_ORDER \
                and _REASON_ORDER[cur] > _REASON_ORDER[cap]:
            payload["reasoning_effort"] = max_re
            changed = True
    return changed

# ---------------------------------------------------------------- upstream call
# 默认浏览器 UA: 部分免费源 (如 freetheai.org) 前置 Cloudflare, 不带 UA 会被 1010 拦截.
# 标准 UA 对所有 OpenAI 兼容提供商均无害.
DEFAULT_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"

def _http_post_json_raw(url, headers, payload, timeout):
    """发送 POST 请求，返回 (status, body, extra_headers).
    extra_headers 用于提取 Retry-After 等响应头.
    
    强制禁用系统代理：避免 HTTP_PROXY/HTTPS_环境变量导致的额外延迟和故障点。
    免费 LLM upstream(agnes/kilo/ovhcloud 等) 大多在国内可直接访问，无需代理。"""
    data = json.dumps(payload).encode("utf-8")
    headers = dict(headers)
    headers.setdefault("User-Agent", DEFAULT_UA)
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    
    # 强制绕过系统代理（HTTP_PROXY/HTTPS_PROXY）
    proxy_handler = urllib.request.ProxyHandler({})
    opener = urllib.request.build_opener(proxy_handler)
    
    try:
        with opener.open(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            extra = dict(resp.headers) if hasattr(resp, 'headers') else {}
            try:
                return resp.status, json.loads(raw), extra
            except Exception:
                return resp.status, {"_raw": raw}, extra
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(body)
        except Exception:
            parsed = {"_raw": body}
        extra = dict(e.headers) if hasattr(e, 'headers') else {}
        return e.code, parsed, extra
    except urllib.error.URLError as e:
        return 0, {"_error": f"network: {e}"}, {}
    except Exception as e:
        return 0, {"_error": f"{e}"}, {}


def http_post_json(url, headers, payload, timeout, mk=None):
    """包装 _http_post_json_raw, 自动把这次上游调用记入活动追踪。

    mk 为凭证槽位标识 (group::model::key_id), 只含槽位不含明文密钥,
    会写进活动步骤, 让面板能显示"这次用的是哪个 Key"。
    """
    _t = ACT.trace(url, key=mk) if ACT else None
    status, body, extra = _http_post_json_raw(url, headers, payload, timeout)
    if _t is not None:
        _t.done(status, body)
    return status, body, extra


def is_temperature_error(status, body):
    """上游拒绝 temperature 参数(如 `temperature` only 1 is allowed for this model)。
    这类 400 是参数不兼容而非配置/鉴权错误, 可用 temperature=1 重试一次自救。"""
    if status != 400:
        return False
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else str(body).lower()
    return "temperature" in txt and any(k in txt for k in (
        "only", "allowed", "must be", "not supported", "unsupported", "invalid value", "must equal"))


def post_chat(url, headers, payload, timeout, mk=None):
    """真实 chat 请求发送: 遇到 temperature 类 400 时, 若请求带了非 1 的 temperature,
    自动用 temperature=1 重试一次(不动原始 payload)。仅此一种 self-heal, 其它错误原样返回。
    返回 3 元组 (status, body, extra_headers), 与 http_post_json 完全兼容。

    注意: 本函数不做网络层重试(单成员只发一次)。同一成员的 47s 耗时来自
    「组内串行锁等待 + 45s 读超时」, 不是内层重试; 换成员由外层 fallback 负责。
    """
    status, body, extra = http_post_json(url, headers, payload, timeout, mk=mk)
    if is_temperature_error(status, body) and isinstance(payload, dict):
        cur = payload.get("temperature")
        # 只有确实带了 temperature 且值不是 1 才重试; 没带或已是 1 重试无意义
        if cur is not None and cur != 1:
            fixed = dict(payload)
            fixed["temperature"] = 1
            if LOG:
                LOG.info("temperature-incompatible HTTP400 from %s (val=%s), retrying with temperature=1",
                         url.split("/")[2] if "//" in url else url, cur)
            status, body, extra = http_post_json(url, headers, fixed, timeout, mk=mk)
            if status == 200 and LOG:
                LOG.info("temperature=1 retry OK for %s",
                         url.split("/")[2] if "//" in url else url)
    return status, body, extra


def is_model_not_found(status, body):
    """上游报固定 model_not_found 说明配置错误, 不应再冷却重试(永久失败)."""
    if status not in (400, 500, 503):
        return False
    b = body or {}
    if isinstance(b, dict):
        msg = json.dumps(b, ensure_ascii=False).lower()
        return "model_not_found" in msg
    return False

def is_rate_limited(status, body):
    if status == 429:
        return True
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else ""
    return any(k in txt for k in ["insufficient_user_quota", "rate limit", "rate_limit",
                                   "quota", "daily limit", "429", "too many requests",
                                   "exceeded your current", "usage limit"])


def is_quota_error_body(status, body):
    """余额/配额耗尽识别 (dict 安全)。

    gw_core.is_quota_error 只吃字符串 body(流式路径传的是原始文本), 而本文件
    非流式路径的 body 是已解析的 dict。这里统一序列化后再判定, 与 gw_core
    同一套关键词口径, 避免 402 Insufficient balance 漏进 unknown 4xx 递进。
    """
    txt = json.dumps(body, ensure_ascii=False) if isinstance(body, dict) else (body or "")
    return gw_core.is_quota_error(status, txt)

def is_server_error(status, body):
    if 500 <= status < 600:
        return True
    if status == 0:
        return True  # 网络错
    return False

def is_auth_error(status):
    return status in (401, 403)

def is_body_too_large(status, body):
    """请求体超过上游免费档长度限制(如 ovh 'Failed to buffer the request body: length limit exceeded').
       对同一个过大请求体, 同组其余成员也会同样拒绝, 重试无意义 -> 交给 sibling-skip 跳过本组。"""
    if status != 400:
        return False
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else ""
    return any(k in txt for k in ["length limit", "length_limit",
                                  "failed to buffer", "payload too large",
                                  "request entity too large"])

def is_upstream_routing_fault(status, body):
    """上游「自己内部出错」却用 4xx 报出来。

    实例: ModelScope 返回
        HTTP 400 {"error":{"message":"routed_dp_rank=2 out of range [0, 1)",
                          "type":"invalid_request_error","code":"invalid_request"}}
    请求体完全合规, 是上游路由把请求派到了不存在的并行实例 (dp_rank) 上。
    这类既不是「我们的参数错」(重试同一个仍然 400, 但不代表模型坏),
    也不是「模型下线」(不该标死) —— 正确做法是短冷却 + 尽快换成员,
    并且同组连续命中多个就本次请求跳过该组, 别把 180s 总时限烧在必然失败的重试上。
    """
    if status not in (400, 422):
        return False
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else str(body or "").lower()
    if any(k in txt for k in (
        "routed_dp_rank", "dp_rank", "data_parallel", "data parallel",
        "no available instance", "no available worker", "no healthy upstream",
        "no available endpoint", "routing error", "route error",
        "inference instance", "instance not ready",
    )):
        return True
    # "out of range [0, 1)" 这类带区间的越界, 只在上游内部索引里出现
    return bool(re.search(r"out of range\s*\[\s*\d+\s*,\s*\d+\s*\)", txt))


def is_waf_blocked(status, body):
    """识别 Cloudflare / 边缘 WAF 拦截 (HTTP 403 + error code: 1010 / cf-mitigated / cloudflare).
    这类 403 不是「key 无效」, 而是 UA/来源被 WAF 拦, 不应走 3600s 永久失效, 用短冷却即可."""
    if status != 403:
        return False
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else str(body).lower()
    return ("1010" in txt) or ("cloudflare" in txt) or ("cf-mitigated" in txt) or ("waf" in txt)

def is_invalid_model(status, body):
    """上游明确说「没这个模型」(404 / model_not_found / Invalid model ID).
    这类是永久性错误(模型下线或改名), 标记进 DEAD_MODELS, 供自动同步剔除."""
    if status == 404:
        return True
    if is_model_not_found(status, body):
        return True
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else ""
    return "invalid model" in txt

# ================================================================ 自动同步
# 定期向上游 /models 拉最新清单, 自动增补新模型 / 剔除已下线或运行时死亡的模型。
# 全部行为由 gateway-config.json 的 "auto_sync" 段控制, 可逐 provider 开关。
SYNC_LOCK  = threading.Lock()
SYNC_STATE = {"enabled": False, "runs": 0, "last_run": None, "last_result": None}
DEAD_MODELS = {}          # "group::model" -> 死因(运行时观测), 供同步剔除
_DEAD_WARNED = set()      # 已提示过的死模型(避免每轮路由重复打日志)

def _dead_models_path():
    p = (CFG.get("auto_sync") or {}).get("dead_models_path") or "dead-models.json"
    # 配置里写的是相对路径, 必须锚到网关目录, 否则会随启动工作目录漂移
    # (从项目根启动 vs 从 llm/ 启动会读写到两个不同的文件)。
    if not os.path.isabs(p):
        p = os.path.join(BASE_DIR, p)
    return p

def load_dead_models():
    """启动时载入历史死亡名单, 避免每轮同步重复探测已知死掉的模型(省配额+省时间)."""
    try:
        with open(_dead_models_path(), "r", encoding="utf-8") as f:
            DEAD_MODELS.update(json.load(f))
        if LOG and DEAD_MODELS:
            LOG.info("loaded %d dead models from history", len(DEAD_MODELS))
    except Exception:
        pass

def model_dead_key(mk):
    """死亡名单按「组::模型」记, 不含凭证槽位。

    模型下线是模型级事实, 与用哪把 key 无关。旧实现直接拿含 key_id 的冷却键
    (group::model::k0) 当索引, 而自动同步剔除时查的是 group::model, 两者永不相等
    -> 死模型实际上从来没被剔除过, 每次请求都还要再撞一次。这里统一归一到两级。
    """
    parts = str(mk).split("::")
    return "::".join(parts[:2]) if len(parts) >= 2 else str(mk)


def is_model_gone(status, body):
    """上游明确说该模型已永久下线/退役 (如 NVIDIA 410 Gone + "reached its end of life")。

    与 404/model_not_found 同类: 永久失败, 重试只会白白消耗时间。
    """
    if status in (410, 451):
        return True
    if status < 400:
        return False
    txt = json.dumps(body, ensure_ascii=False).lower() if isinstance(body, dict) else str(body or "").lower()
    return any(k in txt for k in (
        "end of life", "end-of-life", "no longer available",
        "has been retired", "model retired", "decommission",
        "no longer supported", "has been removed",
        "deprecated and will be", "sunset", "shut down",
    ))


# 上游内部故障(路由/实例层)的连续次数: mk -> (count, ts)。只存内存, 用于冷却升级,
# 不写死亡名单 —— 这类故障是上游运维问题, 修好后应当自动恢复可用。
_FAULT_STREAK = {}
_FAULT_LOCK = threading.Lock()


def _note_upstream_fault(mk):
    """记一次上游内部故障, 返回 (本次冷却秒数, 连续第几次)。

    退避: base, 2x, 4x ... 封顶 upstream_fault_max。10 分钟内没再犯则重新计数,
    这样上游修好后不会因为历史计数被长期重罚。
    """
    cd = CFG.get("cooldown_seconds") or {}
    base = int(cd.get("upstream_fault", 60) or 60)
    cap = int(cd.get("upstream_fault_max", 1800) or 1800)
    now = time.time()
    with _FAULT_LOCK:
        n, ts = _FAULT_STREAK.get(mk, (0, 0))
        if now - ts > 600:
            n = 0
        n += 1
        _FAULT_STREAK[mk] = (n, now)
    sec = min(cap, base * (2 ** max(0, min(n - 1, 5))))
    return sec, n


def _note_group_fault(g, fault_groups, fault_skip_groups):
    """同一次请求内, 同组第 N 个成员报上游内部故障 -> 跳过该组其余成员。

    用独立集合 fault_skip_groups, 而不是复用 ratelimited_groups —— 后者的生效
    还要求组上开 skip_siblings_on_ratelimit, 而「上游路由层坏了」这件事与限速无关,
    不该被那个开关挡住 (modelscope 就没开)。

    阈值: 显式开了 skip_siblings_on_ratelimit 的组(本来就共享限额)用 2,
    其它组用 3 —— 既要止损, 也不能因为两个模型的部署恰好坏了就误杀整组。
    """
    gname = g["name"]
    n = fault_groups.get(gname, 0) + 1
    fault_groups[gname] = n
    threshold = 2 if g.get("skip_siblings_on_ratelimit") else 3
    if n >= threshold and gname not in fault_skip_groups:
        fault_skip_groups.add(gname)
        if LOG:
            LOG.warning("upstream-fault-group-skip %s (%d 个成员本轮报上游内部故障)",
                        gname, n)
    return n


def _fault_stats():
    """给 /status 用: 最近 1 小时内仍在上报的内部故障成员。"""
    now = time.time()
    out = {}
    with _FAULT_LOCK:
        items = list(_FAULT_STREAK.items())
    for k, (n, ts) in items:
        if now - ts <= 3600:
            out[k] = {"count": n, "age_sec": int(now - ts)}
    return out


# ================================================================ P16: 失败递进
# 两类反复"复活再撞"的失败: ① 超时(HTTP 0)固定 120s 冷却, 挂住的上游每次复活又烧 45s;
# ② 未知签名 400 固定 30s 冷却, 必然再 400。两者都按"同成员连续 N 次"做递进冷却,
# 成功即清零(沿用 KEY_STATS.consecutive 已清零的时机)。只存内存, 上游修好后 30 分钟
# 未再犯自动恢复, 不做永久拉黑(避免误杀临时故障)。
_TIMEOUT_STREAK = {}
_TIMEOUT_LOCK = threading.Lock()
_UNKNOWN_STREAK = {}
_UNKNOWN_LOCK = threading.Lock()
# P17: 429 连续计数. 上游明确给了 Retry-After 时尊重上游, 只在走本地默认冷却时递进。
_RL_STREAK = {}
_RL_LOCK = threading.Lock()


def _err_signature(status, body):
    """给未知 4xx 提取稳定签名: 状态码 + 上游 error code(若有) + 消息前 48 字符。
    同一签名才算"同一故障"连续累计, 不同签名的 400 各自独立计数。"""
    sig = "http-%d" % status
    if isinstance(body, dict):
        e = body.get("error")
        if isinstance(e, dict):
            code = e.get("code")
            msg = str(e.get("message") or "")
        else:
            code = body.get("code")
            msg = str(body.get("message") or body.get("error") or "")
        code = str(code or "").lower()
        msg = re.sub(r"\s+", " ", msg).strip().lower()[:48]
        if code:
            sig += "::" + code
        if msg:
            sig += "::" + msg
    return sig


def _note_timeout_streak(mk):
    """记一次超时, 返回 (本次冷却秒, 连续第几次)。120s -> 1h -> 24h 封顶, 30 分钟内没再犯则清零。"""
    now = time.time()
    with _TIMEOUT_LOCK:
        n, ts = _TIMEOUT_STREAK.get(mk, (0, 0))
        if now - ts > 1800:
            n = 0
        n += 1
        _TIMEOUT_STREAK[mk] = (n, now)
    if n <= 1:
        return timeout_cd_default(), n
    if n <= 2:
        return 3600, n
    return 86400, n


def timeout_cd_default():
    try:
        return int((CFG.get("cooldown_seconds") or {}).get("timeout", 120))
    except (TypeError, ValueError):
        return 120


def _note_unknown_streak(mk, sig, status):
    """记一次未知 4xx, 返回 (本次冷却秒, 连续第几次)。30s -> 1h -> 24h, 30 分钟内没再犯清零。
    达到第 3 次起由调用方标死(进自动同步剔除名单)。"""
    now = time.time()
    with _UNKNOWN_LOCK:
        k = mk + "::" + sig
        n, ts = _UNKNOWN_STREAK.get(k, (0, 0))
        if now - ts > 1800:
            n = 0
        n += 1
        _UNKNOWN_STREAK[k] = (n, now)
    if n <= 1:
        return se_cd_default(), n
    if n <= 2:
        return 3600, n
    return 86400, n


def se_cd_default():
    try:
        return int((CFG.get("cooldown_seconds") or {}).get("server_error", 30))
    except (TypeError, ValueError):
        return 30


def _note_ratelimit_streak(mk, upstream_sec, default_sec):
    """记一次 429, 返回 (本次冷却秒, 连续第几次)。

    上游明确给了 Retry-After (upstream_sec != default_sec) 时直接采用上游值——
    那是配额恢复的精确时间, 本地递进没有理由覆盖它; 但仍记计数, 便于诊断。
    只有走本地默认冷却才递进: default -> 1h -> 24h 封顶, 30 分钟未再犯清零。
    """
    try:
        upstream_sec = int(upstream_sec)
        default_sec = int(default_sec)
    except (TypeError, ValueError):
        upstream_sec, default_sec = 0, 60
    now = time.time()
    with _RL_LOCK:
        n, ts = _RL_STREAK.get(mk, (0, 0))
        if now - ts > 1800:
            n = 0
        n += 1
        _RL_STREAK[mk] = (n, now)
    # 账本只关心"哪个组被 429 打了", 组名就是冷却键的第一段。
    if quota_ledger:
        quota_ledger.bump("rl", str(mk).split("::")[0])
    if upstream_sec != default_sec and upstream_sec > 0:
        return upstream_sec, n
    if n <= 1:
        return default_sec, n
    if n <= 2:
        return 3600, n
    return 86400, n


def _clear_failure_streaks(mk):
    """成功时清掉该成员两类失败连续计数(上游已恢复, 别再按历史惩罚)。"""
    with _TIMEOUT_LOCK:
        _TIMEOUT_STREAK.pop(mk, None)
    with _UNKNOWN_LOCK:
        for k in list(_UNKNOWN_STREAK):
            if k.startswith(mk + "::"):
                _UNKNOWN_STREAK.pop(k, None)
    # P17: 429 计数同样在成功时清零
    with _RL_LOCK:
        _RL_STREAK.pop(mk, None)


def _p16_stats():
    now = time.time()
    out = {"timeout_streaks": {}, "unknown_streaks": {}, "ratelimit_streaks": {}}
    with _TIMEOUT_LOCK:
        for k, (n, ts) in _TIMEOUT_STREAK.items():
            if now - ts <= 3600:
                out["timeout_streaks"][k] = {"count": n, "age_sec": int(now - ts)}
    with _UNKNOWN_LOCK:
        for k, (n, ts) in _UNKNOWN_STREAK.items():
            if now - ts <= 3600:
                out["unknown_streaks"][k] = {"count": n, "age_sec": int(now - ts)}
    with _RL_LOCK:
        for k, (n, ts) in _RL_STREAK.items():
            if now - ts <= 3600:
                out["ratelimit_streaks"][k] = {"count": n, "age_sec": int(now - ts)}
    return out


# 判分/重排/向量/审核/语音/OCR 这类模型不适合当「对话模型」:
# 它们照样返回 200, 但会把 prompt 当成素材去打分/续写, 永远给不出我们要的结构化答案。
# 自动同步从 /models 拉全量清单时最容易把它们混进来。
# 实例: modelscope 的 opencompass/CompassJudger-1-32B-Instruct 在 2026-11-24 被自动加入,
# 恰好 agnes 超时触发 fallback, 于是把「小说续写」当成了大纲返回(HTTP 200),
# 管线拿到 4.5KB 散文去解析 JSON, 连重试 3 次都失败。
_NON_CHAT_MARKERS = (
    "judge", "judger", "rerank", "embed", "classif", "reward", "scorer",
    "guard", "safeguard", "moderation", "asr", "whisper", "tts", "ocr",
    "detector", "text-to-speech", "speech-to-text",
    "bge-", "gte-", "e5-", "clip-",
    # 只能输出 tool_call、发普通文本必 400 的专用模型 (2026-12-10 实测
    # kilo::scaledown/toolcall:free -> 400 "requires a non-empty 'tools' array")。
    # 用完整词 toolcall/tool-call, 不含裸 "tool", 避免误伤 qwen3-tool 这类通用模型。
    "toolcall", "tool-call", "tool_call",
)

# 纯生成媒体(生图/生视频/生音乐)模型的强特征词。
# 这类模型只接受 /v1/images/generations 等专用端点, 收到 chat/completions
# 会稳定返回 HTTP 400 "Model is a image generation model ..." ——
# 2026-12-10 auto 路由第 7 次尝试把 novai::doubao-seedream-5.0-pro 当 chat 模型发出去,
# 白耗一次请求还污染冷却状态。根因: auto_discover 把它们写进 LLM 组时带了
# capabilities:["text"](名字含 doubao), 导致 accept_capabilities 过滤放行。
# 这里作为运行时最后防线: 命中强特征即排除, 不依赖配置里的 capabilities 是否正确。
# 注意: 刻意不含 "image"/"vision" 这类宽泛词 —— gpt-4o / gemini / qwen-vl
# 等真多模态对话模型也带图像输入能力, 加了会误杀。误杀时用 allow 白名单救回。
_PURE_GEN_MARKERS = (
    # 生图
    "seedream", "flux", "cogview", "dall-e", "dalle", "imagen", "sdxl",
    "stable-diffusion", "midjourney", "janus", "kolors", "ideogram",
    "recraft", "firefly", "playground",
    # 生视频
    "kling", "hailuo", "sora", "veo", "runway", "luma", "pika",
    "animatediff", "wan2",
    # 生音乐/语音 (避开裸 "udio" —— 它是 "audio" 的子串, 会误杀语音模型)
    "suno", "elevenlabs",
)
_NONCHAT_WARNED = set()


def is_non_chat_model(name):
    """True = 该模型名看起来不是通用对话模型, 不该进 LLM 候选池。

    拦截两类: 判分/重排/向量/审核/语音类(_NON_CHAT_MARKERS),
    以及纯生图/生视频/生音乐类(_PURE_GEN_MARKERS)。

    可用配置微调 (gateway-config.json):
        "model_filter": {"enabled": true, "extra": ["my-bad-model"], "allow": ["judge-x"]}
    allow 优先级最高, 用于「名字像但确实能对话」的例外。
    """
    n = (name or "").strip().lower()
    if not n:
        return False
    f = CFG.get("model_filter") or {}
    if f.get("enabled") is False:
        return False
    for a in (f.get("allow") or []):
        if a and str(a).lower() in n:
            return False
    for t in (list(_NON_CHAT_MARKERS) + list(_PURE_GEN_MARKERS)
              + [str(x).lower() for x in (f.get("extra") or [])]):
        if t and t in n:
            return True
    return False


def mark_dead(mk, reason):
    key = model_dead_key(mk)
    DEAD_MODELS[key] = reason
    if LOG:
        LOG.info("mark-dead %s (%s)", key, reason)
    try:
        p = _dead_models_path()
        tmp = p + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(DEAD_MODELS, f, ensure_ascii=False, indent=2)
        os.replace(tmp, p)
    except Exception:
        pass

# ---------------------------------------------------------------- P6 输出预算
# 免费上游大多不公布 max_output_tokens（实测 pollinations / agnes 的 /models 都没有）。
# 因此「已知输出天花板」有两个来源：① /models 元数据里若有就采信；② 运行时观测
# finish_reason=length 时的 completion_tokens。路由层用它做硬筛，避免把 8192 的
# 长请求发给只能吐 1500 的成员、然后来回切换白耗时间。
OUTB = None
_OUTB_LOCK = threading.Lock()

def _ob_cfg():
    return CFG.get("output_budget") or {}


def _route_need(payload):
    """P16: 选模型用的输出需求(need)。

    调用方常按"最坏情况"写 max_tokens(如一律 8192/16192), 而真实内容几千 token 就够。
    大 need 会把请求推到大模型(慢/贵/易 429), 本来 4096 就够的被硬塞给 64k 成员。
    这里按 payload 内容预估并向下收敛 —— **只用于选模型/预筛, 不改发给上游的 max_tokens**
    (避免把用户真要的长内容砍短)。

    收敛极保守: 仅当 用户值 > 预估×1.5 时才动, 有 4096 下限; 小请求逐字不变。
    开关: config.need_estimate.enabled (缺省=开)。异常一律回落到用户原值。
    """
    try:
        user_max = int((payload or {}).get("max_tokens", 0) or 0)
    except (TypeError, ValueError):
        user_max = 0
    if user_max <= 0:
        return user_max
    try:
        return int(NEED_EST.estimate_need(payload, user_max,
                                          enabled=NEED_EST.cfg_enabled(CFG)))
    except Exception:
        return user_max

def _outb():
    """惰性单例：任何调用点都能安全取到（CFG 未就绪时也能用默认路径）。"""
    global OUTB
    if OUTB is not None:
        return OUTB
    with _OUTB_LOCK:
        if OUTB is None:
            ob = _ob_cfg()
            path = ob.get("path") or os.path.join(BASE_DIR, "out-budget.json")
            OUTB = OUTBUDGET.OutBudget(path, enabled=bool(ob.get("enabled", True)))
    return OUTB

def reset_outb():
    """配置热更新后重建单例（enabled / path 可能变了）。"""
    global OUTB
    with _OUTB_LOCK:
        OUTB = None

def _observe_output(body, group_name, model, payload):
    """用一次 200 响应校准「组::模型」的输出天花板。绝不抛异常。"""
    if not _ob_cfg().get("enabled", True):
        return
    try:
        if not isinstance(body, dict):
            return
        ch = (body.get("choices") or [{}])[0] or {}
        fr = ch.get("finish_reason")
        usage = body.get("usage") if isinstance(body.get("usage"), dict) else {}
        ct = usage.get("completion_tokens") or 0
        if not fr or not ct:
            return
        need = int((payload or {}).get("max_tokens", 0) or 0)
        before = _outb().limit(group_name, model)
        after, changed = _outb().observe(group_name, model, fr, ct, requested_max=need)
        if changed and LOG:
            LOG.info("out-budget: %s::%s out_max %s -> %s (finish=%s, completion=%s, need=%s)",
                     group_name, model, before or "?", after or "?", fr, ct, need or "?")
    except Exception:
        pass

def _http_get_json(url, headers, timeout):
    headers = dict(headers)
    headers.setdefault("User-Agent", DEFAULT_UA)
    req = urllib.request.Request(url, headers=headers, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", "replace")
            try:
                return resp.status, json.loads(raw)
            except Exception:
                return resp.status, {"_raw": raw}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", "replace")
        try:
            return e.code, json.loads(body)
        except Exception:
            return e.code, {"_raw": body}
    except Exception as e:
        return 0, {"_error": str(e)}

def _run_with_deadline(fn, deadline_sec, default=None):
    """在子线程执行 fn, 最多等 deadline_sec 秒, 返回 (结果, 是否超时).

    urllib 的 timeout 只约束单次 recv —— 上游若"能连上但慢滴", 总耗时会远超它,
    所有对外请求(拉清单/探测)都必须再套这层硬 deadline, 否则一个慢上游能拖死整轮同步."""
    box = {}

    def work():
        try:
            box["v"] = fn()
        except Exception:
            box["v"] = default

    t = threading.Thread(target=work, daemon=True)
    t.start()
    t.join(deadline_sec)
    if t.is_alive():
        # P4: daemon 线程无法强杀(Python 限制), 不会阻塞退出, 但慢上游会短暂泄漏一个线程。
        # 至少让超时可观测, 便于定位是哪个上游拖慢。
        try:
            import logging as _lg
            _lg.getLogger("enhanced.gateway").warning(
                "deadline %.1fs exceeded, abandoning background thread (daemon, non-blocking)",
                deadline_sec)
        except Exception:
            pass
        return default, True
    return box.get("v", default), False


def _match_any(text, patterns):
    for p in patterns or []:
        try:
            if re.search(p, text):
                return True
        except re.error:
            if p in text:
                return True
    return False

def _is_free_meta(meta):
    """上游元数据判免费: 兼容多种价格字段格式, 全部为 0 (或无字段) 才算免费.

    支持:
      - Requesty 风格: input_price / output_price (数字字符串或 float)
      - TokenRhythm / OpenRouter 风格: pricing.prompt / pricing.completion
      - OpenAI 风格: per_token 直接标注
    任一字段的实际数值 > 0 → 非免费; 无法判定 (None) → None (让调用方自行决定是否保留).
    """
    def num(v):
        try:
            return float(v)
        except Exception:
            return None

    # 直接字段 (Requesty)
    ip = num(meta.get("input_price"))
    op = num(meta.get("output_price"))

    # 嵌套 pricing 对象 (TokenRhythm / OpenRouter)
    # 注意: 不能用 "or" 连接——0.0 在 Python 里是 falsy 会被截断成 None!
    pricing = meta.get("pricing") if meta.get("pricing") is not None else {}
    if not isinstance(pricing, dict):
        pricing = {}
    if ip is None:
        p_prompt = pricing.get("prompt")
        p_input = pricing.get("input")
        ip = num(p_prompt) if p_prompt is not None else (num(p_input) if p_input is not None else None)
    if op is None:
        p_comp = pricing.get("completion")
        p_output = pricing.get("output")
        op = num(p_comp) if p_comp is not None else (num(p_output) if p_output is not None else None)

    # effective_pricing (某些 upstream 返回扁平化的 effective 价格)
    eff = meta.get("effective_pricing") if meta.get("effective_pricing") is not None else {}
    if not isinstance(eff, dict):
        eff = {}
    if ip is None:
        e_prompt = eff.get("prompt")
        e_input = eff.get("input")
        ip = num(e_prompt) if e_prompt is not None else (num(e_input) if e_input is not None else None)
    if op is None:
        e_comp = eff.get("completion")
        e_output = eff.get("output")
        op = num(e_comp) if e_comp is not None else (num(e_output) if e_output is not None else None)

    if ip is None and op is None:
        return None                      # 无价格信息 -> 无法判定
    return (ip or 0) == 0 and (op or 0) == 0

def fetch_upstream_models(group, pconf):
    """拉上游 /models, 归一化成 [{'id':..., '_meta':{...}}]."""
    path = pconf.get("models_path", "/models")
    url = group["base_url"].rstrip("/") + "/" + path.lstrip("/")
    headers = {"Content-Type": "application/json"}
    key = _first_credential_key(group)   # 与 chat 请求走同一套凭证解析
    if key:
        headers["Authorization"] = "Bearer " + key
    dl = int(pconf.get("fetch_deadline_sec", 60))
    (st, body), timed_out = _run_with_deadline(
        lambda: _http_get_json(url, headers, int(pconf.get("timeout_sec", 20))),
        dl, default=(0, {"_error": "deadline"}))
    if timed_out:
        return None, "deadline>%ss" % dl
    if st != 200:
        return None, "HTTP%s" % st
    if isinstance(body, dict):
        rows = body.get("data") or body.get("models") or []
    elif isinstance(body, list):
        rows = body
    else:
        return None, "bad-payload"
    out = []
    for r in rows:
        if isinstance(r, str):
            out.append({"id": r, "_meta": {}}); continue
        mid = r.get("id") or r.get("name") or r.get("model")
        if mid:
            out.append({"id": mid, "_meta": r})
    return out, None

def _probe_member(group, model, timeout=20, deadline_sec=45):
    """新增前发 1 个极小请求确认模型真能跑(避免拉进"列表有、实际已死"的模型).

    urlopen 的 timeout 只约束单次 recv, 遇到"能连上但慢滴"的上游总耗时会远超它,
    所以再套一层 deadline: 超时即放弃并判为不可用, 不让一个慢模型拖死整轮同步."""
    key = _first_credential_key(group)   # 与 chat 请求走同一套凭证解析
    if key is None:
        return False
    url = group["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    payload = {"model": model, "messages": [{"role": "user", "content": "hi"}],
               "max_tokens": 1, "stream": False}

    # http_post_json 返回 3 元组 (status, body, extra_headers) —— 解包必须 3 项
    (st, _b, _extra), timed_out = _run_with_deadline(
        lambda: http_post_json(url, headers, payload, timeout, mk=member_key(group["name"], model)),
        deadline_sec, default=(0, {}, {}))
    if st != 0 and group.get("shared_daily_limit"):
        USG.record()          # 探测也占共享额度, 计入用量保持账目真实
    if LOG:
        LOG.info("probe %s::%s -> HTTP%s%s", group["name"], model, st,
                 " (deadline exceeded)" if timed_out else "")
    return st == 200

def _member_protected(m, pconf):
    """被保护的成员永不被自动同步删除 (用户手工置顶的)."""
    if m.get("pinned") or m.get("manual"):
        return True
    return m.get("model") in (pconf.get("keep") or [])

def sync_one_group(group, pconf):
    """同步单个 provider 的成员列表. 返回变更摘要 dict."""
    rows, err = fetch_upstream_models(group, pconf)
    if rows is None:
        return {"group": group["name"], "ok": False, "error": err}

    # 1) 只要免费模型 (按上游价格元数据)
    skipped_not_free = 0
    if pconf.get("require_free"):
        kept = []
        for r in rows:
            meta = r.get("_meta") or {}
            has_price = any(k in meta for k in ("input_price", "output_price", "pricing"))
            verdict = _is_free_meta(meta)
            if has_price and verdict is True:
                kept.append(r)
        skipped_not_free = len(rows) - len(kept)
        rows = kept

    # 2) include / exclude 正则
    inc = pconf.get("include_patterns") or []
    exc = pconf.get("exclude_patterns") or []
    if inc:
        rows = [r for r in rows if _match_any(r["id"], inc)]
    if exc:
        rows = [r for r in rows if not _match_any(r["id"], exc)]

    # 3) 数量上限
    mx = int(pconf.get("max_members", 0) or 0)
    if mx and len(rows) > mx:
        rows = rows[:mx]

    upstream = {r["id"]: r for r in rows}
    # P6: 把上游 /models 里公布的输出上限写进观测库。多数免费源没有这个字段，
    # 取不到就保持「未知」，未知成员不参与硬筛（避免误杀），只靠运行时观测补齐。
    if pconf.get("apply_output_budget", True):
        _ob = _outb()
        for _rid, _r in upstream.items():
            _om = OUTBUDGET.extract_upstream_limit(_r.get("_meta") or {})
            if _om:
                try:
                    _ob.set_upstream(group["name"], _rid, _om)
                except Exception:
                    pass
    members = group.get("members", [])
    have = {m.get("model") for m in members}

    mode = pconf.get("mode", "replace")          # replace | add_only
    prune_dead = bool(pconf.get("prune_dead", True))

    # 4) 剔除: 已下线 或 运行时观测死亡
    removed, new_members = [], []
    for m in members:
        mid = m.get("model")
        if _member_protected(m, pconf):
            new_members.append(m); continue
        if mode != "add_only":
            if mid not in upstream:
                removed.append("%s (delisted)" % mid); continue
            mk = member_key(group["name"], mid)
            if prune_dead and mk in DEAD_MODELS:
                removed.append("%s (dead: %s)" % (mid, DEAD_MODELS[mk])); continue
        new_members.append(m)

    # 5) 增补
    order_start = int(pconf.get("order_start", 20))
    idx = 0
    added = []
    non_chat_skipped = []
    for rid, r in upstream.items():
        if rid in have:
            continue
        if is_non_chat_model(rid):
            non_chat_skipped.append(rid)
            continue
        meta = r.get("_meta") or {}
        d = dict(pconf.get("defaults") or {})
        if pconf.get("apply_upstream_meta"):
            if meta.get("context_window"):
                try: d["ctx"] = int(meta["context_window"])
                except Exception: pass
            for src, dst in (("supports_vision", "vision"),
                             ("supports_tool_calling", "tools"),
                             ("supports_reasoning", "reasoning")):
                if src in meta:
                    d[dst] = bool(meta[src])
            # P6: 上游若带输出上限，落到成员字段上（面板可见、候选构建优先用它）
            _om = OUTBUDGET.extract_upstream_limit(meta)
            if _om:
                d["out_max"] = _om
        nm = {"model": rid}
        nm.update(d)
        # A2: 同步阶段写入任务类型能力标签(模型能干什么任务), 供展示与可选 accept_capabilities 过滤
        nm["capabilities"] = EG.derive_capabilities(rid, meta)
        nm["order"] = order_start + idx
        nm["auto"] = True
        if pconf.get("probe_before_add") and not _probe_member(
                group, rid,
                timeout=int(pconf.get("probe_timeout_sec", 20)),
                deadline_sec=int(pconf.get("probe_deadline_sec", 45))):
            mark_dead(member_key(group["name"], rid), "probe-failed")
            continue
        new_members.append(nm)
        added.append(rid)
        idx += 1

    group["members"] = new_members
    if non_chat_skipped and LOG:
        LOG.info("[%s] 跳过 %d 个非对话模型: %s", group["name"],
                 len(non_chat_skipped), ", ".join(non_chat_skipped[:8]))
    return {"group": group["name"], "ok": True, "upstream_matched": len(upstream),
            "skipped_not_free": skipped_not_free, "added": added, "removed": removed,
            "skipped_non_chat": non_chat_skipped,
            "members": len(new_members)}

def _trim_backups(max_backups):
    try:
        prefix = os.path.basename(CONFIG_PATH) + ".bak-"
        files = sorted([f for f in os.listdir(BASE_DIR) if f.startswith(prefix)])
        while len(files) > max(0, int(max_backups)):
            old = files.pop(0)
            os.remove(os.path.join(BASE_DIR, old))
    except Exception:
        pass

def save_cfg_atomic(cfg, backup=True, max_backups=5):
    """原子写配置: 先备份, 再写 .tmp, 最后 os.replace (断电也不留半截文件)."""
    if backup:
        try:
            import shutil
            ts = time.strftime("%Y%m%d-%H%M%S")
            shutil.copy2(CONFIG_PATH, CONFIG_PATH + ".bak-" + ts + ".json")
            _trim_backups(max_backups)
        except Exception as e:
            if LOG:
                LOG.warning("config backup failed: %r", e)
    tmp = CONFIG_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, CONFIG_PATH)

def run_auto_sync(reason="manual", force_dry_run=None):
    """跑一轮自动同步. 热更新: 成功后原子替换全局 CFG, 在途请求不受影响.
    force_dry_run=True 时只算差异不落盘 (用于人工预览)."""
    global CFG
    with SYNC_LOCK:
        acfg = CFG.get("auto_sync") or {}
        dry = bool(acfg.get("dry_run")) if force_dry_run is None else bool(force_dry_run)
        t0 = time.time()
        # 在深拷贝上同步一次: 成功则原子落盘并热替换 CFG, 失败则 CFG 原样不动
        apply_cfg = json.loads(json.dumps(CFG))
        results, changed = [], False
        for g in apply_cfg.get("groups", []):
            if g.get("managed") is False:
                results.append({"group": g["name"], "ok": True,
                                "skipped": "managed=false (no auto-sync)"})
                continue
            p = (acfg.get("providers") or {}).get(g["name"]) or {}
            if not p.get("enabled"):
                results.append({"group": g["name"], "ok": True, "skipped": "auto_sync off"})
                continue
            try:
                r = sync_one_group(g, p)
            except Exception as e:
                r = {"group": g["name"], "ok": False, "error": repr(e)}
            results.append(r)
            if r.get("ok") and (r.get("added") or r.get("removed")):
                changed = True
        out = {"ok": True, "reason": reason, "changed": changed,
               "dry_run": dry, "secs": round(time.time() - t0, 2),
               "results": results}
        if changed and not dry:
            save_cfg_atomic(apply_cfg, backup=bool(acfg.get("backup", True)),
                            max_backups=int(acfg.get("max_backups", 5)))
            CFG = apply_cfg
            out["saved"] = True
        SYNC_STATE["runs"] = SYNC_STATE.get("runs", 0) + 1
        SYNC_STATE["last_run"] = time.time()
        SYNC_STATE["last_result"] = out
        if LOG:
            LOG.info("auto-sync(%s) changed=%s dry_run=%s %s", reason, changed,
                     out["dry_run"], json.dumps(out, ensure_ascii=False)[:900])
        return out

def start_auto_sync_thread():
    acfg = CFG.get("auto_sync") or {}
    SYNC_STATE["enabled"] = bool(acfg.get("enabled"))
    if not acfg.get("enabled"):
        if LOG:
            LOG.info("auto-sync: disabled")
        return None
    interval = max(60, int(acfg.get("interval_sec", 21600)))
    delay = int(acfg.get("on_start_delay_sec", 8))

    def loop():
        if acfg.get("on_start", True):
            time.sleep(delay)
            try:
                run_auto_sync("startup")
            except Exception as e:
                if LOG:
                    LOG.error("auto-sync startup error: %r", e)
        while True:
            time.sleep(interval)
            try:
                run_auto_sync("scheduled")
            except Exception as e:
                if LOG:
                    LOG.error("auto-sync error: %r", e)

    t = threading.Thread(target=loop, name="auto-sync", daemon=True)
    t.start()
    if LOG:
        LOG.info("auto-sync: enabled, interval=%ss, on_start=%s", interval,
                 acfg.get("on_start", True))
    return t


# ---------------------------------------------------------- 运行时健康巡检
# auto_sync 只负责"上游清单里有没有这个模型";
# 它无法回答"这个模型现在还免费吗" —— 尤其百炼/魔塔的 /models 不返回价格。
# 本线程负责运行时复查: 定期发 1-token 探测, 失效的禁用, 恢复的重新启用。
HEALTH_STATE = {"enabled": False, "runs": 0, "last_run": None,
                "last_result": None}

# 结构性不可用 -> 该禁用 (区别于"只是忙")
_HEALTH_BAD_KINDS = ("PAID", "GONE", "NOACCESS", "QUOTA", "UNSUPPORTED")
# 暂时性问题 -> 不禁用, 下次再试
_HEALTH_SOFT_KINDS = ("RATELIMIT", "TIMEOUT", "ERROR")


def _probe_member_detail(group, model, timeout=20, deadline_sec=45):
    """探测单个成员, 返回 (kind, detail, status). 比 _probe_member 多带回错误原因."""
    key = _first_credential_key(group)   # 与 chat 请求走同一套凭证解析
    if key is None:
        return "NOKEY", "凭证未配置", 0
    url = group["base_url"].rstrip("/") + "/chat/completions"
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = "Bearer " + key
    payload = {"model": model,
               "messages": [{"role": "user", "content": "hi"}],
               "max_tokens": 1, "stream": False}
    # 注意: http_post_json 返回 3 元组 (status, body, extra_headers),
    # 解包必须写成 3 项, 写成 2 项会 ValueError (原 _probe_member 有此 bug, 已一并修)
    (st, body, _extra), timed_out = _run_with_deadline(
        lambda: http_post_json(url, headers, payload, timeout, mk=member_key(group["name"], model)),
        deadline_sec, default=(0, {}, {}))
    if st != 0 and group.get("shared_daily_limit"):
        USG.record()
    kind, detail = _classify_probe(st, body)
    if kind == "TIMEOUT" and timed_out:
        detail = "deadline %ss exceeded" % deadline_sec
    return kind, detail, st


def _classify_probe(status, body):
    """把上游返回归一成状态分类 (与 probe_free.classify 同语义, 轻量内联版).

    单独抽出来是因为: 网关进程内不该依赖 probe_free.py 这个运维脚本,
    两者判定规则必须保持一致, 改动时请同步改另一处。"""
    txt = json.dumps(body, ensure_ascii=False).lower() \
        if isinstance(body, dict) else str(body or "").lower()
    if status == 200:
        return "FREE", ""
    # 410 Gone / "reached its end of life" 这类永久下线: 与 404 同等处理,
    # 否则会落到 ERROR 里被当成偶发失败, 面板测试按钮看着像"网络问题"。
    if is_model_gone(status, body):
        return "GONE", _err_brief(body) or ("HTTP%s" % status)
    # 上游内部路由/实例故障: 不是权限也不是模型问题, 单独一类, 免得面板显示成"参数错/出错"
    if is_upstream_routing_fault(status, body):
        return "UPSTREAM", _err_brief(body) or ("HTTP%s" % status)
    paid = bool(re.search(
        r"arrearage|欠费|余额不足|insufficient\s*balance|payment\s*required|"
        r"quota\s*exceed|exceeded\s*your\s*current\s*quota|"
        r"budget.*(exhaust|exceed|limit)|额度.*(不足|耗尽|用完)|预算.*(不足|耗尽|超出)",
        txt, re.I))
    unsupported = bool(re.search(
        r"no\s*provider\s*supported|unsupported\s*model|不支持该模型", txt, re.I))
    # 2026-12-10: 结构性「模型类型不匹配」错误 —— 这类模型放在 chat 池里
    # 永远不可能成功(400), 必须在同步/健康巡检阶段就 enabled=false 从根源剔除,
    # 而不是等运行时撞到 400 再事后补救。
    #   * amd d3/d3-flash: "Model d3 is not a chat model; call /v1/systemone instead"
    #   * kilo scaledown/toolcall: "requires a non-empty 'tools' array"
    #   * 生图模型误入 chat: "Model is a image generation model, use /v1/images/..."
    wrong_type = bool(re.search(
        r"not\s+a\s+chat\s+model|use\s+post\s+/v1/images|"
        r"image\s+generation\s+model|requires\s+a\s+non-empty\s+['\"]?tools['\"]?\s*array|"
        r"call\s+/v1/\S+\s+instead\s+of", txt, re.I))
    gone = bool(re.search(
        r"invalid\s*model|model\s*not\s*found|does\s*not\s*exist|"
        r"model.*(unavailable|deprecat)", txt, re.I))
    if status in (401, 403):
        return ("PAID" if paid else "NOACCESS"), _err_brief(body)
    if wrong_type or unsupported:
        return "UNSUPPORTED", _err_brief(body)
    if gone:
        return "GONE", _err_brief(body)
    if status == 404:
        return "GONE", _err_brief(body)
    if status == 429:
        return ("QUOTA" if paid or "budget" in txt else "RATELIMIT"), _err_brief(body)
    if status == 0:
        return "TIMEOUT", _err_brief(body) or "timeout"
    return "ERROR", _err_brief(body) or ("HTTP%s" % status)


def _err_brief(body, n=140):
    try:
        if isinstance(body, dict):
            e = body.get("error")
            if isinstance(e, dict):
                m = e.get("message") or e.get("code")
                if m:
                    return str(m)[:n]
            if body.get("message"):
                return str(body["message"])[:n]
    except Exception:
        pass
    return re.sub(r"\s+", " ", str(body or "")).strip()[:n]


def run_health_check(reason="manual", force_full=False):
    """复查一轮各组成员, 双向同步 enabled 状态。

    - 启用的探测出结构性错误 -> enabled=false (记 disabled_reason)
    - 曾被自动禁用的若探测通过  -> enabled=true (清掉原因)

    分两种模式 (为了省配额 + 缩短单轮耗时):
      常规巡检 (默认): 只探测【启用中】的成员 —— 保证当前路由表里都是活的。
      完整巡检 (每 recover_every_runs 轮一次, 或 force_full=True):
        额外探测【被自动禁用】的成员, 看上游是否恢复(如账户充了额度)。
    """
    global CFG
    with SYNC_LOCK:
        acfg = CFG.get("auto_sync") or {}
        hcfg = acfg.get("health_check") or {}
        if not hcfg.get("enabled"):
            return {"ok": True, "skipped": "health_check off"}

        timeout = int(hcfg.get("timeout_sec", 25))
        workers = max(1, int(hcfg.get("workers", 4)))
        retries = int(hcfg.get("retries", 1))
        rdelay = int(hcfg.get("retry_delay_sec", 6))
        auto_disable = bool(hcfg.get("auto_disable", True))
        auto_recover = bool(hcfg.get("auto_recover", True))
        every = max(1, int(hcfg.get("recover_every_runs", 4)))

        runs = int(HEALTH_STATE.get("runs", 0))
        full = force_full or ((runs % every) == 0)

        apply_cfg = json.loads(json.dumps(CFG))
        disabled, recovered, soft = [], [], []
        t0 = time.time()

        for g in EG.active_groups(apply_cfg.get("groups", [])):
            gname = g.get("name")
            if g.get("managed") is False:
                # 按模型限速的免费池 (如 unorouter): 巡检会白白烧掉每模型 1/min 或 1/60min 额度
                continue
            # 无凭证的组跳过; 免密钥组返回 "" (不是 None), 仍要参与巡检
            if _first_credential_key(g) is None:
                continue
            # 常规只查启用的; 完整巡检才把"被自动禁用的"也拉进来试恢复
            targets = [m for m in g.get("members", [])
                       if EG.is_enabled(m)
                       or (full and m.get("disabled_reason"))]
            if not targets:
                continue

            def work(m):
                mid = m.get("model")
                last = ("ERROR", "?", 0)
                for i in range(retries + 1):
                    kind, detail, st = _probe_member_detail(
                        g, mid, timeout, max(timeout + 5, 45))
                    last = (kind, detail, st)
                    if kind == "FREE" or kind in _HEALTH_BAD_KINDS:
                        break
                    if i < retries:
                        time.sleep(rdelay)
                return mid, last

            with ThreadPoolExecutor(max_workers=workers) as ex:
                futs = [ex.submit(work, m) for m in targets]
                for f in as_completed(futs):
                    try:
                        mid, (kind, detail, st) = f.result()
                    except Exception as e:
                        continue
                    mm = next((x for x in targets if x.get("model") == mid), None)
                    if mm is None:
                        continue
                    if kind == "FREE":
                        # no_auto_enable: 明确标注为「按量计费/禁止自动启用」的成员
                        # (如智谱 glm-5.x) 即使探测能通也绝不自动恢复 ——
                        # 「能调通」不等于「免费」, 探测成功只会白白扣掉余额.
                        if (EG.is_disabled(mm) and auto_recover
                                and not mm.get("no_auto_enable")):
                            mm["enabled"] = True
                            mm.pop("disabled_reason", None)
                            mm.pop("disabled_at", None)
                            mm["recovered_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                            recovered.append("%s::%s" % (gname, mid))
                    elif kind in _HEALTH_BAD_KINDS:
                        if EG.is_enabled(mm) and auto_disable:
                            mm["enabled"] = False
                            mm["disabled_reason"] = "%s: %s" % (kind, detail)
                            mm["disabled_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
                            disabled.append("%s::%s (%s)" % (gname, mid, kind))
                    else:
                        soft.append("%s::%s (%s)" % (gname, mid, kind))

        out = {"ok": True, "reason": reason, "mode": "full" if full else "routine",
               "disabled": disabled, "recovered": recovered,
               "soft_skipped": soft,
               "checked": len(disabled) + len(recovered) + len(soft),
               "secs": round(time.time() - t0, 2)}
        if disabled or recovered:
            save_cfg_atomic(apply_cfg, backup=bool(acfg.get("backup", True)),
                            max_backups=int(acfg.get("max_backups", 5)))
            CFG = apply_cfg
            out["saved"] = True
        else:
            out["saved"] = False

        HEALTH_STATE["runs"] = HEALTH_STATE.get("runs", 0) + 1
        HEALTH_STATE["last_run"] = time.time()
        HEALTH_STATE["last_result"] = out
        if LOG:
            LOG.info("health-check(%s) checked=%d disabled=%d recovered=%d",
                     reason, out["checked"], len(disabled), len(recovered))
        return out


def start_health_check_thread():
    acfg = CFG.get("auto_sync") or {}
    hcfg = acfg.get("health_check") or {}
    HEALTH_STATE["enabled"] = bool(hcfg.get("enabled"))
    if not hcfg.get("enabled"):
        if LOG:
            LOG.info("health-check: disabled")
        return None
    interval = max(60, int(hcfg.get("interval_sec", 21600)))
    delay = int(hcfg.get("on_start_delay_sec", 45))

    def loop():
        if hcfg.get("on_start", True):
            time.sleep(delay)
            try:
                run_health_check("startup")
            except Exception as e:
                if LOG:
                    LOG.error("health-check startup error: %r", e)
        while True:
            time.sleep(interval)
            try:
                run_health_check("scheduled")
            except Exception as e:
                if LOG:
                    LOG.error("health-check error: %r", e)

    t = threading.Thread(target=loop, name="health-check", daemon=True)
    t.start()
    if LOG:
        LOG.info("health-check: enabled, interval=%ss, on_start=%s",
                 interval, hcfg.get("on_start", True))
    return t

# ---------------------------------------------------------------- gateway core
def build_candidates():
    """
    构建有序候选成员列表(凭证池模式).
    每个成员 × 每个凭证 = 一个候选项, 按能力序 + 凭证顺序排列.
    """
    candidates = []
    _ob = _outb()
    # 停用判断统一走 core.availability: 与 /v1/models、/status 同源,
    # 保证「能被调用的集合」和「对外暴露的集合」永远一致。
    for g in EG.active_groups(CFG["groups"]):
        cred_list = build_credential_list(g)
        for m in EG.active_members(g):
            # 已判定永久死亡的模型直接不进候选: 不给它再撞一次的机会。
            # (自动同步会把它从配置里剔除, 这里是"剔除生效前"的兜底)
            dk = "%s::%s" % (g["name"], m.get("model"))
            if dk in DEAD_MODELS:
                if dk not in _DEAD_WARNED:
                    _DEAD_WARNED.add(dk)
                    if LOG:
                        LOG.info("skip dead model %s (%s)", dk, DEAD_MODELS[dk])
                continue
            # 判分/重排/向量类模型不进候选: 它们会 200 返回一段"看起来像回答"的垃圾,
            # 让调用方以为成功 (实例见 is_non_chat_model 注释)。
            if is_non_chat_model(m.get("model")):
                if dk not in _NONCHAT_WARNED:
                    _NONCHAT_WARNED.add(dk)
                    if LOG:
                        LOG.info("skip non-chat model %s (%s)", dk,
                                 "判分/重排/向量/审核/语音类，不适合当对话模型")
                continue
            for key_id, key_val, fallback in cred_list:
                m2 = dict(m)
                m2["_group"] = g
                m2["_key"] = key_val
                m2["_key_id"] = key_id
                m2["_fallback_model"] = fallback
                # 组/成员偏好分 (auto 路由的档内排序依据, 高者优先)。
                # 成员级 priority 覆盖组级; 都没有就是 0, 与历史行为完全一致。
                try:
                    m2["_priority"] = int(m.get("priority")
                                          if m.get("priority") is not None
                                          else (g.get("priority") or 0))
                except (TypeError, ValueError):
                    m2["_priority"] = 0
                # P6: 输出天花板 —— 成员静态字段优先，其次查运行时观测库。
                # 未知(0) 表示「上游没公布也没观测到」，路由层不做硬筛。
                if not m2.get("out_max"):
                    try:
                        m2["out_max"] = _ob.limit(g["name"], m2.get("model"))
                    except Exception:
                        m2["out_max"] = 0
                candidates.append(m2)
    
    # 按能力序: vision>tools>ctx, 再按 key_id 顺序(凭证顺序已保), 最后按 order
    def sort_key(m):
        return (
            -int(m.get("vision", 0)),
            -int(m.get("tools", 0)),
            -int(m.get("ctx", 0)),
            m.get("_key_id", ""),
            int(m.get("order", 99))
        )
    candidates.sort(key=sort_key)
    return candidates

def probe_concurrent_keys(g, model, available_creds, payload, timeout=10, max_workers=3):
    """P2-10: 并发探测同一模型的多 key，取首个成功(HTTP 200)的真实响应。

    返回 (mk, status, body, resp_headers)；全部失败返回最后一个失败结果(供调用方记入
    attempts_log)，无可用凭证返回 None。

    背景: 多 key 组(如 agnes 2 key)串行逐 key 尝试会叠加超时(每个 _group_timeout 秒)，
    首字延迟极高。并发探测把同一份真实请求体同时发往多个 key，任一先返回 200 即胜出并
    立即返回，显著降低延迟。

    注意:
      * 各 key 都会收到同一份真实请求体，首个 200 胜出后其余请求不会被取消(urllib 无法
        中断在途请求)，仅丢弃其结果。故建议仅对「无按次计费 / 免费池」组启用 concurrent_probe，
        否则可能对同一请求向多个 key 同时计费。
      * 探测不计入 NovAI/FreeTheAI 每日额度、不走组级 RPM 闸门与并发信号量(否则会自相矛盾地
        串行化)，仅做纯上游探测；失败时调用方会继续走串行 fallback 链补做冷却与记账。
    """
    if not available_creds:
        return None

    url = g["base_url"].rstrip("/") + "/chat/completions"
    fwd = dict(payload)
    fwd["model"] = model
    _apply_group_transforms(g, fwd)

    def _one(kid, kval):
        headers = {"Content-Type": "application/json", "User-Agent": DEFAULT_UA}
        if kval:
            headers["Authorization"] = f"Bearer {kval}"
        mk = member_key(g["name"], model, kid)
        try:
            status, body, resp_headers = http_post_json(url, headers, fwd, timeout, mk=mk)
        except Exception as e:  # noqa: BLE001
            return mk, 0, {"_error": str(e)}, {}
        return mk, status, body, resp_headers

    n = max(1, min(max_workers, len(available_creds)))
    ex = ThreadPoolExecutor(max_workers=n)
    futures = [ex.submit(_one, kid, kval) for kid, kval, _fb in available_creds]
    first_ok = None
    failed = []
    try:
        for fut in as_completed(futures):
            mk, status, body, resp_headers = fut.result()
            if status == 200 and first_ok is None:
                first_ok = (mk, status, body, resp_headers)
                break
            failed.append((mk, status, body, resp_headers))
    finally:
        # 取消尚未开始的; 在途请求让其自行结束(urllib 无法中断, 不阻塞返回)
        try:
            ex.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            ex.shutdown(wait=False)
    if first_ok is not None:
        return first_ok
    if failed:
        return failed[-1]
    return None


def _handle_chat_raw(payload, handler=None):
    """一次完整请求: 跨组轮询成员, 冷却切换, 全耗尽立即 429.

    护栏 (防「调用方早已放弃, 网关却卡在 fallback 链里空转」):
      * max_request_sec 总体时限: 单请求总耗时封顶, 不会再出现几十分钟的悬挂。
      * 客户端失联检测: fallback 链每轮开始前探一下下游 socket, 客户端已断开就立刻中止。

    组级限制 (仅对配置了相应字段的组生效, 如 amd, 见 gateway-config.json):
      * rate_limit.rpm + max_concurrency: 主动令牌桶限速 + 并发信号量, 把上游账号/单 key
        限额(如 amd 20 次/分、8 并发)变成网关侧可控的 429, 避免白撞。
      * request_timeout_sec: 覆盖全局 per-attempt 超时(如 amd 放宽到 90s 防热门模型排队误杀)。
      * max_reasoning_effort: 超标推理档位钳到上限(AMD 组内档位不通用, 交集仅 low/medium)。
      * normalize_system: developer 角色转 system, 多条 system 合并到首位(两个 Qwen 要求)。
    """
    timeout = CFG.get("request_timeout_sec", 60)
    max_req = int(CFG.get("max_request_sec", 180))
    _deadline = time.monotonic() + max_req
    # 编码 agent 标记 (_eg_harness): 只在本进程内使用, 转发前必须剥掉。
    # 它的作用只有一个 —— 工具块被压缩策略丢掉时要明确报错, 而不是让 agent
    # 以为"模型这一轮没想调工具"。
    _agent_req = bool((payload or {}).get("_eg_harness"))
    if _agent_req:
        payload = dict(payload)
        payload.pop("_eg_harness", None)
    client_gone = [False]
    timed_out = [False]

    def _abort():
        if not _client_alive(handler):
            client_gone[0] = True
            return True
        if time.monotonic() > _deadline:
            timed_out[0] = True
            return True
        return False
    cooldowns = CFG.get("cooldown_seconds", {})
    rl_cd = cooldowns.get("rate_limited", 60)
    se_cd = cooldowns.get("server_error", 30)
    auth_cd = cooldowns.get("auth_error", 3600)
    # 余额/配额耗尽 (402/403 insufficient_quota): 与 auth_error 分开, 短于 1h 鉴权冷却。
    # 2026-12-10 novai::glm-5 返回 402 "Insufficient balance" 却落进 unknown 4xx
    # 签名递进(第 3 次才标死), 这里补齐非流式路径缺失的 quota 识别。
    try:
        quota_cd = int(cooldowns.get("quota_exhausted", 1800) or 1800)
    except (TypeError, ValueError):
        quota_cd = 1800
    # 读超时(HTTP 0)与 5xx 分开冷却: 挂住的上游 30 秒后又被选中, 每次都要再等满
    # 30~45s 才失败, 一次请求连撞多个就是几分钟。默认 120s, 可用
    # cooldown_seconds.timeout 调整。
    try:
        timeout_cd = int(cooldowns.get("timeout", max(120, int(se_cd) * 2)))
    except (TypeError, ValueError):
        timeout_cd = 120
    concurrent_probe = CFG.get("concurrent_probe", False)
    probe_timeout = CFG.get("probe_timeout_sec", 10)
    max_workers = CFG.get("max_probe_workers", 3)
    attempts_log = []  # 必须在精确匹配分支之前声明, 否则非 200 时 UnboundLocalError
    novai_charged = [False]  # 单次请求内对 NovAI 只记账一次 (文本+图片共享桶)
    freetheai_charged = [False]  # 单次请求内对 FreeTheAI 只记账一次 (每日 50 次)

    # 同请求内「遇到 429/503 即跳过该组其余成员」: 免费池(如 unorouter/kilo)的 :free 模型
    # 往往共享同一账号限额, 一个被限速基本代表同组其它也限了, 没必要在同一次请求里逐个撞。
    # 仅对显式开启 skip_siblings_on_ratelimit 的组生效, 避免误杀真正独立的模型。
    ratelimited_groups = set()
    # 上游明确说「这把 key 要等很久」(Retry-After ≥ 阈值) 时, 同组其余成员在同一次
    # 请求里也不必再试: 它们共享同一个账号额度, 再撞只会把总时限烧光。
    # 只在组内只有一把凭证时生效 —— 多凭证是多账号, 兄弟 key 可能还有额度。
    saturated_groups = set()
    # 同请求内, 同组有多少个成员报「上游内部故障」(如 modelscope routed_dp_rank 越界)。
    # 这是上游运维问题, 与 key/额度无关, 但同样不值得把期限烧在逐个成员上。
    fault_groups = {}
    fault_skip_groups = set()

    # 前置校验: messages 缺失/为空时, 直接 400, 不要白白遍历整个 fallback 链撞每个上游
    msgs = (payload or {}).get("messages")
    if not isinstance(msgs, list) or len(msgs) == 0:
        return 400, {"error": {
            "message": "field messages is required (must be a non-empty list)",
            "type": "invalid_request", "param": "messages"}}, None

    candidates = build_candidates()

    # Round-robin: 默认旧内容 hash (相同请求→相同轮转, 便于调试);
    # rotation.mode=counter 时改用线程安全全局递增, 避免相同 prompt 固定打同一组。
    _rr_seed = (str(msgs)[:80] + "||" + str((payload or {}).get("model") or "")).encode("utf-8", errors="replace")
    _rr_offset = gw_core.rotation_offset(len(candidates), salt="llm:%s" % ((payload or {}).get("model") or ""))
    if _rr_offset is None:  # 回落旧 hash 行为 (默认)
        _rr_offset = int(hashlib.sha256(_rr_seed).hexdigest(), 16) % max(len(candidates), 1)
    if _rr_offset:
        candidates = candidates[_rr_offset:] + candidates[:_rr_offset]

    # A5: 显式指定的本地小窗口模型 —— 先按组预算裁剪, 再做下面的 ctx 硬筛。
    # 不先裁的话 est_tokens > ctx 会让该成员被直接跳过, 最终返回 400
    # (等价于 llama-server 的 "exceeds the available context size")。
    _um0 = (payload or {}).get("model")
    if _um0:
        _ex0 = next((c for c in candidates if c["model"] == _um0), None)
        _lim0 = int((_ex0 or {}).get("_group", {}).get("max_prompt_tokens") or 0)
        if _lim0 > 0:
            payload = dict(payload)
            _a0 = _fit_local_payload(payload, _lim0, agent=_agent_req)
            if LOG and _a0:
                LOG.info("CTX_FIT(pre) %s limit=%d acts=%s", _um0, _lim0, ",".join(_a0))
            if "tools-required" in _a0:
                # 点名的本地模型窗口装不下工具声明, 而调用方是编码 agent:
                # 丢工具等于让它失去手脚, 只能明确拒绝并说明怎么自救。
                return 400, {"error": {
                    "message": "model %s 的上下文窗口装不下请求里的工具声明 "
                               "(max_prompt_tokens=%d); 请改用 auto 让网关挑一个"
                               "能装下的成员, 或减少历史/工具数量" % (_um0, _lim0),
                    "type": "invalid_request", "code": "tools_required"}}, None

    # A1: 估算请求上下文 token 数(无 tokenizer 依赖, 偏保守高估, 避免漏筛导致上游静默截断)
    est_tokens = estimate_tokens(payload)

    # ---- P14: 能力路由 (auto 别名 / 点名装不下时安全降级) ----
    # 调用方不该知道网关有哪些模型、各自输出上限。它只声明"输出多少"
    # (max_tokens)，网关据此从候选池挑 out_max 装得下且当前可用的成员。
    # 两种入口: model=auto/auto:xxx (意图别名) / model=具体模型但 out_max<need。
    # 产物是重排后的 candidates: fit 在前、unknown 次之、too_small 垫底；
    # 组内保留原顺序(含 round-robin)，同档内仍有轮询随机性。
    # P16: 先按调用方内容预估 need(向下收敛)。**只用于选模型**, 发给上游的
    # max_tokens 一律保持用户原值, 避免把用户真要的长内容砍短。
    _need_route = _route_need(payload)
    _cap = CAPROUTE.plan(candidates, (payload or {}).get("model"),
                         _need_route,
                         hard=bool(_ob_cfg().get("enabled", True)))
    if LOG:
        _um_route = (payload or {}).get("max_tokens", 0)
        if _need_route and _um_route and _need_route != _um_route:
            LOG.info("need-estimate: user_max=%s -> route_need=%s (upstream unchanged)",
                     _um_route, _need_route)
    _cap_mode = _cap["reason"] in ("auto_capability", "output_budget_downgrade")
    # 死局: 所有成员 out_max 已知且都装不下 -> 明确 413, 不再静默放行截断成半截 JSON。
    # 调用方可据此 failover 到有长输出能力的直连模型, 或走上层续写拼接。
    if _cap_mode and _cap.get("deadlock"):
        _dmsg = ("no available model can fit max_tokens=%d (all %d candidates have "
                 "known out_max < need); reduce output or use a long-output model"
                 % (_cap["need"], len(candidates)))
        if LOG:
            LOG.warning("capability-route DEADLOCK: %s", _dmsg)
        return 413, {"error": {
            "message": _dmsg, "type": "output_budget", "code": "output_budget_deadlock",
            "detail": {"need": _cap["need"], "candidates": len(candidates),
                       "max_known_out": max([int(m.get("out_max", 0) or 0)
                                             for m in candidates] or [0])}}}, None
    if _cap_mode:
        candidates = _cap["ranked"]
        if LOG:
            LOG.info("capability-route: requested=%s need=%s reason=%s -> %s (fit=%d, prio=%d)",
                     _cap["requested"] or "(auto)", _cap["need"], _cap["reason"],
                     _cap["selected"] or "-", _cap["fit"],
                     int(_cap.get("selected_priority") or 0))
    elif (_cap.get("auto") and _cap.get("reason") == "no_budget"
          and int(_cap.get("selected_priority") or 0) > 0):
        # 没写 max_tokens 的短请求: 没有预算信号可筛, 但组偏好仍要生效,
        # 否则"让某组当首选"只在大请求上有效、小请求静默回到随机轮转。
        candidates = _cap["ranked"]
        if LOG:
            LOG.info("capability-route: requested=(auto) need=0 reason=group_priority -> %s (prio=%d)",
                     _cap["selected"] or "-", int(_cap.get("selected_priority") or 0))

    # 用户直接指定了模型 ID: 精确匹配，跳过 fallback 链
    # P14: auto 别名 / 点名装不下时跳过精确匹配，改用能力重排后的 fallback 链，
    # 避免把 16192 token 的长请求硬发给 out_max=4096 的模型导致截断。
    user_model = (payload or {}).get("model")
    if user_model and not _cap_mode:
        exact = next((m for m in candidates if m["model"] == user_model), None)
        if exact:
            g = exact["_group"]
            mk = member_key(g["name"], exact["model"], exact.get("_key_id"))
            headers = {"Content-Type": "application/json", "User-Agent": DEFAULT_UA}
            if exact["_key"] is not None and exact["_key"] != "":
                headers["Authorization"] = f"Bearer {exact['_key']}"
            # NovAI / FreeTheAI 每日免费额度
            if g["name"] == "novai":
                ok, qmsg, _u, _l = QUOTA.reserve("text_image")
                if not ok:
                    return 429, {"error": {"message": qmsg, "code": "novai_quota_exhausted"}}, None
            elif g["name"] == "freetheai":
                ok, qmsg, _u, _l = QUOTA.reserve("freetheai")
                if not ok:
                    return 429, {"error": {"message": qmsg, "code": "freetheai_quota_exhausted"}}, None
            # A1: 组级 RPM 限速 (如 amd 账号级 20 次/分) -> 主动 429 + Retry-After
            ok_rl, ra = _group_rpm_acquire(g["name"])
            if not ok_rl:
                return 429, {"error": {"message": f"{g['name']} group rate limit (rpm) reached, retry after {ra}s",
                                        "code": "group_rate_limited"}}, None
            url = g["base_url"].rstrip("/") + "/chat/completions"
            fwd = dict(payload)
            fwd["model"] = exact["model"]
            _apply_group_transforms(g, fwd)
            # negative_prompt 智能路由: 不支持负向的源会自动拼入 system prompt
            fwd = gw_core.prepare_neg_for_member(fwd, exact.get("_group"), exact)
            with _group_semaphore(g["name"]):
                status, body, resp_headers = post_chat(url, headers, fwd, _group_timeout(g), mk=mk)
            if status == 200:
                if KEY_STATS:
                    KEY_STATS.record_success(mk)
                _post_success_cooldown(g, mk)
                if LOG:
                    LOG.info("OK via %s (user-specified)", mk)
                _observe_output(body, g["name"], exact["model"], payload)
                return 200, body, mk
            if is_waf_blocked(status, body):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "waf_blocked")
                CD.set(mk, 60, f"waf-blocked HTTP{status}")
                if LOG:
                    LOG.info("WAF-blocked via %s HTTP%d (user-specified), cooled 60s", mk, status)
                attempts_log.append((mk, f"waf HTTP{status}", body))
            elif is_quota_error_body(status, body):
                # 与 fallback 链/流式同口径: 余额耗尽走配额冷却, 不当鉴权错。
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "quota_exhausted")
                CD.set(mk, quota_cd, f"quota exhausted HTTP{status}")
                _mark_saturation(g, quota_cd, saturated_groups)
                if quota_ledger:
                    quota_ledger.bump("quota", g["name"])
                attempts_log.append((mk, f"quota-exhausted HTTP{status}", body))
            elif is_auth_error(status):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "auth_error")
                if KEY_STATS and KEY_STATS.get_consecutive_failures(mk) >= 2:
                    KEY_STATS.mark_invalid(mk, f"auth_error consecutive x2")
                    if LOG:
                        LOG.warning("KEY INVALID %s (auth_error x2)", mk)
                CD.set(mk, auth_cd, f"auth {status}")
                attempts_log.append((mk, f"auth-{status}", body))
            elif is_rate_limited(status, body):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "rate_limited")
                ratelimited_groups.add(g["name"])
                # 与 fallback 链同口径: Retry-After 头优先, 其次解析响应体里的
                # "retry in 1800s" / "every 30 min" 这类文案, 否则只冷却默认时长,
                # 免费池会在窗口期内被反复撞 (每次都是一次必然失败的等待)。
                retry_after = gw_core.get_retry_after(resp_headers, rl_cd, body)
                # P17: 上游 Retry-After 优先; 只有走本地默认冷却时才按连续次数递进
                _rsec, _rn = _note_ratelimit_streak(mk, retry_after, rl_cd)
                if retry_after != rl_cd:
                    if LOG:
                        LOG.info("using Retry-After=%ds for %s", retry_after, mk)
                CD.set(mk, _rsec, f"429/quota (HTTP {status}) x{_rn} -> cool {_rsec}s")
                # 饱和判断必须用上游原始 Retry-After, 不能用本地递增值冒充:
                # 本地递进只是"我们少撞这个成员", 不代表上游配额耗尽、同组兄弟也没用。
                _mark_saturation(g, retry_after, saturated_groups)
                attempts_log.append((mk, f"rate-limited HTTP{status}", body))
            elif is_server_error(status, body):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "server_error")
                # 503 全渠道繁忙 / 超时(HTTP 0): 同组其余成员本请求内跳过(超时仅限开了 skip 的组)
                if status == 503 or (status == 0 and g.get("skip_siblings_on_ratelimit")) or (status == 400 and is_body_too_large(status, body) and g.get("skip_siblings_on_ratelimit")):
                    ratelimited_groups.add(g["name"])
                # P16: 超时(HTTP 0) 走递进冷却, 与主 fallback 链同一套计数
                if status == 0:
                    _tsec, _tn = _note_timeout_streak(mk)
                    CD.set(mk, _tsec, f"timeout HTTP0 x{_tn} -> cool {_tsec}s")
                else:
                    CD.set(mk, se_cd, f"5xx (HTTP {status})")
                attempts_log.append((mk, f"server-err HTTP{status}", body))
            elif is_model_not_found(status, body):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "model_not_found")
                CD.set(mk, 86400, f"model_not_found HTTP{status} (config error, permanent)")
                mark_dead(mk, f"model_not_found HTTP{status}")
                attempts_log.append((mk, f"model_not_found HTTP{status}", body))
            elif is_model_gone(status, body):
                # 410 Gone / "reached its end of life" 等: 模型永久退役, 重试无意义
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "model_gone")
                CD.set(mk, 86400 * 30, f"model gone HTTP{status} (permanent)")
                mark_dead(mk, f"model-gone HTTP{status}")
                attempts_log.append((mk, f"model-gone HTTP{status}", body))
            elif is_invalid_model(status, body):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "invalid_model")
                CD.set(mk, 86400, f"invalid model HTTP{status} (permanent)")
                mark_dead(mk, f"invalid-model HTTP{status}")
                attempts_log.append((mk, f"invalid-model HTTP{status}", body))
            elif is_upstream_routing_fault(status, body):
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "upstream_fault")
                _fcd, _fn = _note_upstream_fault(mk)
                CD.set(mk, _fcd, f"upstream-fault HTTP{status} x{_fn}")
                _note_group_fault(g, fault_groups, fault_skip_groups)
                if LOG:
                    LOG.warning("upstream-fault via %s HTTP%d x%d (%ds): %s",
                                mk, status, _fn, _fcd, _err_brief(body)[:120])
                attempts_log.append((mk, f"upstream-fault HTTP{status}", body))
            else:
                if KEY_STATS:
                    KEY_STATS.record_failure(mk, "other_error")
                # P16: 未知 4xx 走签名递进冷却, 第 3 次起标死
                _usig = _err_signature(status, body)
                _usec, _un = _note_unknown_streak(mk, _usig, status)
                CD.set(mk, _usec, f"other HTTP{status} x{_un} -> cool {_usec}s")
                if _un >= 3:
                    mark_dead(mk, f"unknown-4xx repeated HTTP{status} ({_usig})")
                attempts_log.append((mk, f"http-{status}", body))
            # 精确匹配也失败，走 fallback 链
            attempts_log.append((mk, "user-specified-failed", body))
            if LOG:
                LOG.info("FAIL via %s (user-specified) HTTP %s -> fallback chain", mk, status)

            # ---- 加固主源容错: 指定模型失败时, 先串行重试同组同模型的其他凭证 ----
            # 背景: 用户显式指定 agnes-2.5-flash 这类付费模型时, 精确匹配只取排序第一的 key
            # (k1)。若 k1 偶发超时(HTTP 0), 旧逻辑直接跳进 fallback 链去撞一堆几乎必然失败的
            # 免费模型(kilo/ovhcloud/internai...), 每个 25-30s, 180s 期限在轮到本组 k2 之前
            # 就耗尽 -> 明明同组还有可用 key 却报全失败。此处在同组同模型内先把其余 key 试完,
            # 只有网络/服务端类瞬时故障(status 0 或 5xx)才重试; auth/model_not_found 等永久
            # 错误不重试, 直接走 fallback。命中 200 立即返回, 不进 fallback 链。
            if status == 0 or is_server_error(status, body):
                siblings = [c for c in candidates
                            if c["model"] == user_model
                            and c["_group"]["name"] == g["name"]
                            and c.get("_key_id") != exact.get("_key_id")]
                for sib in siblings:
                    if _abort():
                        break
                    sib_mk = member_key(g["name"], sib["model"], sib.get("_key_id"))
                    if not CD.available(sib_mk):
                        continue
                    sib_headers = {"Content-Type": "application/json", "User-Agent": DEFAULT_UA}
                    if sib["_key"] is not None and sib["_key"] != "":
                        sib_headers["Authorization"] = f"Bearer {sib['_key']}"
                    sib_url = g["base_url"].rstrip("/") + "/chat/completions"
                    sib_fwd = dict(payload)
                    sib_fwd["model"] = sib["model"]
                    _apply_group_transforms(g, sib_fwd)
                    try:
                        with _group_semaphore(g["name"]):
                            s_status, s_body, s_hdrs = post_chat(sib_url, sib_headers, sib_fwd, _group_timeout(g), mk=sib_mk)
                    except Exception:
                        s_status, s_body, s_hdrs = 0, {"_error": "sibling retry exception"}, {}
                    if s_status == 200:
                        if KEY_STATS:
                            KEY_STATS.record_success(sib_mk)
                        _post_success_cooldown(g, sib_mk)
                        if LOG:
                            LOG.info("OK via %s (user-specified sibling retry after primary failed)", sib_mk)
                        _observe_output(s_body, g["name"], sib["model"], payload)
                        return 200, s_body, sib_mk
                    if KEY_STATS:
                        KEY_STATS.record_failure(sib_mk, "server_error" if is_server_error(s_status, s_body) else "other_error")
                    CD.set(sib_mk, se_cd, f"sibling-retry HTTP {s_status}")
                    attempts_log.append((sib_mk, f"sibling-retry HTTP{s_status}", s_body))
                    if LOG:
                        LOG.info("sibling-retry FAIL %s HTTP %s", sib_mk, s_status)
            # ---- end 加固主源容错 ----

    limit = timeout
    tried = 0

    # P2-10: 并发 key 探测 - 当启用且有多 key 时，先并发探测同一模型的多个 key
    if concurrent_probe and len(candidates) > 0:
        # 按模型分组，每组内并发探测
        from collections import defaultdict
        model_groups = defaultdict(list)
        for m in candidates:
            model_groups[(m["_group"]["name"], m["model"])].append(m)

        for (gname, model), model_cands in model_groups.items():
            if len(model_cands) <= 1:
                continue  # 单 key 不需要并发
            g = model_cands[0]["_group"]
            cred_list = build_credential_list(g)
            # 候选: 本组内可用(未冷却)的凭证。注意: 不再用 `and kval` 过滤掉免 key 空串,
            # 因为护栏要按「是否含真实密钥」决定是否并发, 而非先把免 key 排除掉。
            available_creds = [(kid, kval, fb) for kid, kval, fb in cred_list
                              if CD.available(member_key(gname, model, kid))]
            if len(available_creds) <= 1:
                continue
            # 硬护栏(P2-10 安全): 仅对「全部免 key (kval 均为空串)」的组并发探测。
            # 带真实密钥的组(如 agnes 3 key)若并发, 同一条真实请求会同时打向多个密钥,
            # 而 urllib 无法中断在途请求 -> 即便只取一个胜者, 其余 key 上游也已消耗额度/计费,
            # 形成费用放大。凡含真实密钥的组一律跳过并发探测, 退回串行兜底链(上一 key 失败才
            # 试下一 key, 绝不会为同一次请求无谓地打多个付费 key)。
            if any(kval for _kid, kval, _fb in available_creds):
                continue
            if LOG:
                LOG.info("CONCURRENT_PROBE started for %s::%s (%d keys)",
                        gname, model, len(available_creds))
            result = probe_concurrent_keys(g, model, available_creds, payload,
                                          timeout=probe_timeout,
                                          max_workers=max_workers)
            if result:
                mk, status, body, resp_headers = result
                if status == 200:
                    if KEY_STATS:
                        KEY_STATS.record_success(mk)
                    if LOG:
                        LOG.info("OK via %s (concurrent probe, %ds)", mk, probe_timeout)
                    _observe_output(body, gname, model, payload)
                    return 200, body, mk
                # 并发探测失败，记录到 attempts_log 后继续串行流程
                attempts_log.append((mk, f"concurrent-probe-failed HTTP{status}", body))

    # A1: 候选总数 + ctx 跳过计数(用于上下文死局兜底)
    candidate_total = len(candidates)
    ctx_skipped = 0

    # ---- P6: 输出预算硬筛的全局判定 ----
    # need = 调用方明确要求的一次性输出上限。已知天花板 < need 的成员直接不发请求，
    # 省掉「必然截断 + 解析失败 + 重试」的往返。
    # 死局兜底: 若没有任何成员（含未知）装得下，则不强筛、退化为 best-effort 放行,
    # 否则长请求会直接全耗尽，比拿到截断结果更糟且无从判断。
    # P16: 硬筛/软排也用「按内容预估并向下收敛后」的 need, 与上面 CAPROUTE 同一口径。
    # 否则会出现自相矛盾: 能力路由按收敛后的 need 选了小模型, 这里又按用户虚高的
    # max_tokens 把它筛掉。发给上游的 max_tokens 仍是用户原值(在 payload 里未改)。
    _need_out = _route_need(payload)
    _ob_cfg_rt = _ob_cfg()
    _ob_hard = bool(_ob_cfg_rt.get("enabled", True)) and bool(_ob_cfg_rt.get("hard_filter", True))
    _ob_fit_exists = True
    if _ob_hard and _need_out:
        _caps = [int(m.get("out_max", 0) or 0) for m in candidates]
        _ob_fit_exists = any((not c) or c >= _need_out for c in _caps)
        if not _ob_fit_exists and LOG:
            LOG.warning("out-budget: 无成员可达 max_tokens=%d (最大已知 out_max=%d)，"
                        "退化为 best-effort 放行", _need_out, max(_caps) if _caps else 0)
    # 软排（可选，默认关）：已知够用的排最前，未知的排最后，已知不够的居中。
    # 只在显式开启时改变轮询顺序；sort 稳定，同档内保持原有 ctx/key/order 次序。
    if _ob_cfg_rt.get("soft_rank") and _need_out:
        def _ob_rank(_m):
            _c = int(_m.get("out_max", 0) or 0)
            if _c >= _need_out:
                return 0
            return 1 if _c else 2
        candidates.sort(key=_ob_rank)
    out_skipped = 0

    for m in candidates:
        if _abort():
            break
        g = m["_group"]
        # 凭证池模式下包含 key_id
        mk = member_key(g["name"], m["model"], m.get("_key_id"))
        # A1: 上下文窗口硬筛 —— 估算 token 数超过模型 ctx 则本请求跳过(不发请求/不进冷却)
        ctx = int(m.get("ctx", 0) or 0)
        if ctx > 0 and est_tokens > ctx:
            attempts_log.append((mk, "ctx-too-small (est %d > ctx %d)" % (est_tokens, ctx), None))
            ctx_skipped += 1
            continue
        # P6: 输出预算硬筛 —— 已知天花板不够的成员跳过(不发请求、不进冷却)
        if _ob_hard and _need_out and _ob_fit_exists:
            _om = int(m.get("out_max", 0) or 0)
            if _om and _need_out > _om:
                attempts_log.append((mk, "output-budget-too-small (need %d > out_max %d)"
                                     % (_need_out, _om), None))
                out_skipped += 1
                continue
        # 同请求内: 本组已被 429/503 标记 -> 跳过其余成员(免费池共享限额), 省无效尝试
        if g.get("skip_siblings_on_ratelimit") and g["name"] in ratelimited_groups:
            attempts_log.append((mk, "sibling-skip (group rate-limited this request)", None))
            continue
        if g["name"] in fault_skip_groups:
            attempts_log.append((mk, "sibling-skip (group upstream-fault this request)", None))
            continue
        # 跨请求: 之前某个请求把本组标成饱和(CD 里 组::*::*), 这里整组跳过。
        # 没有这一步, "组饱和"只活在单个请求的内存 set 里, 下一个请求照样从头撞。
        if g["name"] not in saturated_groups and not CD.available(_sat_key(g["name"])):
            saturated_groups.add(g["name"])
            if LOG:
                LOG.info("group-cooled %s (saturation recorded by an earlier request)", g["name"])
        # 同请求内: 上游要求等很久(如 UnoRouter 的 1800s) -> 本组其余成员直接跳过
        if g["name"] in saturated_groups:
            attempts_log.append((mk, "group-saturated (upstream asked a long retry-after)", None))
            continue
        if not CD.available(mk):
            continue
        if m["_key"] is None and m["_key"] != "":
            attempts_log.append((mk, "no-key", None))
            CD.set(mk, 0, "no key configured")
            continue
        # Requesty 组: 全局限额检查
        if g.get("shared_daily_limit"):
            rem = USG.remaining(g["shared_daily_limit"])
            if rem <= 0:
                CD.set(mk, rl_cd, "requesty daily limit (200) exhausted")
                continue
        # NovAI 组: 文本+图片共享每日 10 次
        if g["name"] == "novai" and not _novai_try_charge(mk, attempts_log, novai_charged):
            continue
        # FreeTheAI 组: 每日 50 次免费调用
        if g["name"] == "freetheai" and not _freetheai_try_charge(mk, attempts_log, freetheai_charged):
            continue

        headers = {"Content-Type": "application/json", "User-Agent": DEFAULT_UA}
        if m["_key"] is not None and m["_key"] != "":
            headers["Authorization"] = f"Bearer {m['_key']}"
        # A1: 组级 RPM 限速: 限速组直接跳过该候选(让其他组兜底), 并记录
        ok_rl, ra = _group_rpm_acquire(g["name"])
        if not ok_rl:
            attempts_log.append((mk, f"group-rpm-limited (retry {ra}s)", None))
            continue
        url = g["base_url"].rstrip("/") + "/chat/completions"
        # 关键: 把占位 model 改写为本成员的真实 model ID, 否则上游报 model_not_found
        fwd_payload = dict(payload)
        fwd_payload["model"] = m["model"]
        _apply_group_transforms(g, fwd_payload)
        # 组内并发信号量: 同组最多 max_concurrency 个在途, 避免打满组织级并发额度
        with _group_semaphore(g["name"]):
            status, body, resp_headers = post_chat(url, headers, fwd_payload, _group_timeout(g), mk=mk)
        tried += 1
        if status == 200:
            if g.get("shared_daily_limit"):
                USG.record()
                _warn_if_requesty_high()
            if KEY_STATS:
                KEY_STATS.record_success(mk)
            _clear_failure_streaks(mk)  # P16: 上游已恢复, 清掉超时/未知4xx 递进计数, 别再按历史惩罚
            # UnoRouter 等按模型限速的免费池: 用过后按模型级窗口冷却 -> 自动轮换
            _post_success_cooldown(g, mk)
            # 轮换日志：如果当前 key_id 与上一次不同，记录轮换事件
            if LOG and tried > 1:
                LOG.info("CREDENTIAL_SWITCH %s key=%s (attempt %d)",
                         g["name"], m.get("_key_id", "unknown"), tried)
            if LOG:
                LOG.info("OK via %s (attempt %d)", mk, tried)
            _observe_output(body, g["name"], m["model"], payload)
            return 200, body, mk
        if is_waf_blocked(status, body):
            # WAF 拦截(如 freetheai 的 Cloudflare 1010): 短冷却 60s, 不当成 key 失效
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "waf_blocked")
            CD.set(mk, 60, f"waf-blocked HTTP{status}")
            if LOG:
                LOG.info("WAF-blocked via %s HTTP%d (Cloudflare/edge), cooled 60s", mk, status)
            attempts_log.append((mk, f"waf HTTP{status}", body))
            continue
        if is_quota_error_body(status, body):
            # 余额/配额耗尽 (402/403 insufficient_quota / Arrearage): 不是 key 失效,
            # 同 key 仍可调免费模型, 只按 model 级配额冷却, 不当鉴权错等 1 小时。
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "quota_exhausted")
            CD.set(mk, quota_cd, f"quota exhausted HTTP{status}")
            _mark_saturation(g, quota_cd, saturated_groups)
            if quota_ledger:
                quota_ledger.bump("quota", g["name"])
            attempts_log.append((mk, f"quota-exhausted HTTP{status}", body))
            continue
        if is_auth_error(status):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "auth_error")
            # 连续 2 次 auth 错误 → 永久失效
            if KEY_STATS and KEY_STATS.get_consecutive_failures(mk) >= 2:
                KEY_STATS.mark_invalid(mk, f"auth_error consecutive x2")
                if LOG:
                    LOG.warning("KEY INVALID %s (auth_error x2)", mk)
            CD.set(mk, auth_cd, f"auth {status}")
            attempts_log.append((mk, f"auth-{status}", body))
            continue
        if is_rate_limited(status, body):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "rate_limited")
            ratelimited_groups.add(g["name"])
            # P2-7 + P17: Retry-After 头优先, 否则本地默认冷却按连续次数递进
            retry_after = gw_core.get_retry_after(resp_headers, rl_cd, body)
            _rsec, _rn = _note_ratelimit_streak(mk, retry_after, rl_cd)
            if retry_after != rl_cd:
                if LOG:
                    LOG.info("using Retry-After=%ds for %s", retry_after, mk)
            CD.set(mk, _rsec, f"429/quota (HTTP {status}) x{_rn} -> cool {_rsec}s")
            # 同主循环: 饱和判断用上游原始值, 本地递进不能冒充配额耗尽
            _mark_saturation(g, retry_after, saturated_groups)
            attempts_log.append((mk, f"rate-limited HTTP{status}", body))
            continue
        if is_server_error(status, body):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "server_error")
            # 503 全渠道繁忙 / 超时(HTTP 0, 整组网关疑似挂掉): 同组其余成员本请求内跳过。
            # 503 维持原有全组生效; 超时仅对开了 skip_siblings_on_ratelimit 的组生效, 避免误杀单成员偶发慢。
            if status == 503 or (status == 0 and g.get("skip_siblings_on_ratelimit")) or (status == 400 and is_body_too_large(status, body) and g.get("skip_siblings_on_ratelimit")):
                ratelimited_groups.add(g["name"])
                if status == 0 and LOG:
                    LOG.info("sibling-skip %s (timeout HTTP 0, group %s this request)",
                             mk, g["name"])
            # P16: 超时(HTTP 0) 按"同成员连续超时次数"递进冷却 120s->1h->24h, 不再固定 120s
            # 反复复活烧总时限; 5xx 维持原 server_error 冷却(上游修好会自然恢复)。
            if status == 0:
                _tsec, _tn = _note_timeout_streak(mk)
                CD.set(mk, _tsec, f"timeout HTTP0 x{_tn} -> cool {_tsec}s")
                if _tn >= 2 and LOG:
                    LOG.warning("timeout-streak %s x%d, escalating to %ds", mk, _tn, _tsec)
            else:
                CD.set(mk, se_cd, f"5xx (HTTP {status})")
            attempts_log.append((mk, f"server-err HTTP{status}", body))
            continue
        # model_not_found = 配置错误(占位 model 透传/上游无此模型), 永久冷却, 不再重试
        if is_model_not_found(status, body):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "model_not_found")
            CD.set(mk, 86400, f"model_not_found HTTP{status} (config error, permanent)")
            mark_dead(mk, f"model_not_found HTTP{status}")   # 供自动同步剔除
            attempts_log.append((mk, f"model_not_found HTTP{status}", body))
            continue
        # 410 / "end of life" = 模型永久退役, 标死并长期冷却, 不再重试
        if is_model_gone(status, body):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "model_gone")
            CD.set(mk, 86400 * 30, f"model gone HTTP{status} (permanent)")
            mark_dead(mk, f"model-gone HTTP{status}")
            attempts_log.append((mk, f"model-gone HTTP{status}", body))
            continue
        # 404 / Invalid model ID = 模型已下线或改名, 同样标记死亡
        if is_invalid_model(status, body):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "invalid_model")
            CD.set(mk, 86400, f"invalid model HTTP{status} (permanent)")
            mark_dead(mk, f"invalid-model HTTP{status}")
            attempts_log.append((mk, f"invalid-model HTTP{status}", body))
            continue
        # 上游内部路由/实例故障 (如 modelscope `routed_dp_rank=2 out of range [0,1)`):
        # 请求体合规、模型也没下线, 属于上游运维问题 —— 短冷却 + 指数退避, 不标死。
        if is_upstream_routing_fault(status, body):
            if KEY_STATS:
                KEY_STATS.record_failure(mk, "upstream_fault")
            _fcd, _fn = _note_upstream_fault(mk)
            CD.set(mk, _fcd, f"upstream-fault HTTP{status} x{_fn}")
            _gn = _note_group_fault(g, fault_groups, fault_skip_groups)
            if LOG:
                LOG.warning("upstream-fault via %s HTTP%d x%d (%ds, group hits %d): %s",
                            mk, status, _fn, _fcd, _gn, _err_brief(body)[:120])
            attempts_log.append((mk, f"upstream-fault HTTP{status}", body))
            continue
        # 其他 4xx (如参数错): P16 按"同成员同签名连续次数"递进冷却 30s->1h->24h,
        # 不再固定 30s 反复再撞; 第 3 次起标死, 交给自动同步剔除, 彻底别再撞。
        if KEY_STATS:
            KEY_STATS.record_failure(mk, "other_error")
        _usig = _err_signature(status, body)
        _usec, _un = _note_unknown_streak(mk, _usig, status)
        CD.set(mk, _usec, f"other HTTP{status} x{_un} -> cool {_usec}s")
        if _un >= 3:
            mark_dead(mk, f"unknown-4xx repeated HTTP{status} ({_usig})")
            if LOG:
                LOG.warning("unknown-4xx %s x%d %s -> mark-dead, cool %ds",
                            mk, _un, _err_brief(body)[:80], _usec)
        attempts_log.append((mk, f"http-{status}", body))

    # A1: 上下文死局兜底 —— 全部候选都因 ctx 太小被跳过且从未真正发起请求,
    # 直接返回明确 400, 避免进入冷却等待空转.
    if candidate_total > 0 and ctx_skipped >= candidate_total and tried == 0:
        if LOG:
            LOG.warning("CTX-EXHAUSTED: all %d candidates exceed request context (~%d tokens)",
                        candidate_total, est_tokens)
        return 400, {"error": {"message":
                    "request context (~%d tokens) exceeds all available models' max context window"
                    % est_tokens, "code": "context_too_long"}}, None

    # ---- 全部不可用 ----
    # 看是否只是暂时全冷却 → 等到最早一个恢复
    # P4 修复: 冷却键必须用 candidates (含 build_candidates 动态注入的 _key_id),
    # 不能用 CFG["groups"][i]["members"] 原始配置 —— 后者没有 _key_id,
    # 凭证池组的键(形如 g::model::key_id)永远匹配不上, 导致 earliest 恒 None -> 立即 429。
    all_keys = [member_key(m["_group"]["name"], m["model"], m.get("_key_id"))
                for m in candidates]
    # 组级饱和也要参与"最早恢复"计算: 整组被冷却时成员键还没到期, 但组键有明确时间。
    all_keys += [_sat_key(m["_group"]["name"]) for m in candidates]
    earliest = CD.earliest(all_keys)
    if earliest and CD.until and time.monotonic() < earliest[1] \
            and not (client_gone[0] or timed_out[0]):
        wait = int(earliest[1] - time.monotonic()) + 1
        if LOG:
            LOG.info("all members in cooldown; waiting %ds for %s", wait, earliest[0])
        time.sleep(min(wait, 5))
        # 再试一轮(简短), 仍全冷却才真正 429
        for m in candidates:
            if _abort():
                break
            mk = member_key(m["_group"]["name"], m["model"], m.get("_key_id"))
            # A1: 重试路径同样按 ctx 硬筛(纯 ctx 不足不会因冷却改变)
            _ctx = int(m.get("ctx", 0) or 0)
            if _ctx > 0 and est_tokens > _ctx:
                continue
            # 同请求内被限速组的其余成员也跳过(同免费池共享限额)
            if m["_group"].get("skip_siblings_on_ratelimit") and m["_group"]["name"] in ratelimited_groups:
                continue
            if not CD.available(mk) or m["_key"] is None:
                continue
            # 组级跳过必须在"再试一轮"里同样生效: 否则主循环按饱和跳掉的兄弟,
            # 会在这里被重新捞起来再打一次(实测: 单凭证组 429 后仍打了第二个成员)。
            if m["_group"]["name"] in saturated_groups or m["_group"]["name"] in fault_skip_groups:
                continue
            if not CD.available(_sat_key(m["_group"]["name"])):
                continue
            if m["_group"]["name"] == "novai" and not _novai_try_charge(mk, attempts_log, novai_charged):
                continue
            if m["_group"]["name"] == "freetheai" and not _freetheai_try_charge(mk, attempts_log, freetheai_charged):
                continue
            headers = {"Content-Type": "application/json"}
            if m["_key"] is not None and m["_key"] != "":
                headers["Authorization"] = f"Bearer {m['_key']}"
            # A1: 组级 RPM 限速闸门
            ok_rl, _ra = _group_rpm_acquire(m["_group"]["name"])
            if not ok_rl:
                break
            url = m["_group"]["base_url"].rstrip("/") + "/chat/completions"
            # 该重试路径需显式改写 model 为本成员(否则会带原始 model 打错上游)
            retry_payload = dict(payload)
            retry_payload["model"] = m["model"]
            _apply_group_transforms(m["_group"], retry_payload)
            with _group_semaphore(m["_group"]["name"]):
                status, body, resp_headers = post_chat(url, headers, retry_payload, _group_timeout(m["_group"]), mk=mk)
            if status == 200:
                if m["_group"].get("shared_daily_limit"):
                    USG.record()
                if KEY_STATS:
                    KEY_STATS.record_success(mk)
                _post_success_cooldown(m["_group"], mk)
                if LOG:
                    LOG.info("OK via %s (retry-after-wait)", mk)
                _observe_output(body, m["_group"]["name"], m["model"], payload)
                return 200, body, mk
            break
    # 客户端已断开 / 超过总时限: 不要在无人接收的响应上继续空转, 并给活动一个明确结局
    if client_gone[0]:
        if LOG:
            LOG.warning("CLIENT GONE mid-request (%d attempts); abandoning activity",
                        len(attempts_log))
        return 499, {"error": {"message": "client disconnected before completion",
                               "code": "client_gone"}}, None
    if timed_out[0]:
        if LOG:
            LOG.warning("REQUEST DEADLINE exceeded (%ds, %d attempts); abandoning",
                        max_req, len(attempts_log))
        return 504, {"error": {"message": "request exceeded max_request_sec=%d" % max_req,
                               "code": "deadline_exceeded",
                               "retry_after_sec": 5}}, None

    # 真正全耗尽
    if LOG:
        LOG.warning("ALL MEMBERS EXHAUSTED. attempts=%s", attempts_log)
    detail = {
        "attempts": [{"member": a[0], "status": a[1], "body": a[2]} for a in attempts_log],
        # 注意: earliest_recovery 是「最早恢复的成员键」(历史字段, 保持原样);
        # 客户端要的等待秒数在 retry_after_sec / Retry-After 头里。
        "earliest_recovery": earliest[0] if earliest else None,
        "retry_after_sec": _pool_retry_after_sec(candidates),
        "note": "所有免费成员均不可用(耗尽/冷却). 请手动切换到付费模型."
    }
    return 429, {"error": {"message": "free-pool exhausted", "code": "free_pool_exhausted",
                            "detail": detail}}, None

def handle_models():
    """只列出真实可调用的模型 (组启用 且 成员启用)。

    以前这里遍历全量配置, 把巡检禁用 / 手工停用的成员也暴露给客户端,
    导致客户端选中后必然失败; 现与 build_candidates 共用同一套判断。
    """
    out = {"object": "list", "data": []}
    for g, m in EG.iter_active(CFG.get("groups", [])):
        # 与 build_candidates 同口径: 已判定永久死亡的模型不对外暴露,
        # 避免客户端选中一个必定失败(或会被静默换模型)的 ID。
        if ("%s::%s" % (g["name"], m.get("model"))) in DEAD_MODELS:
            continue
        # 非对话模型(判分/重排/向量/审核...)不对外暴露, 否则客户端选了必然拿到垃圾
        if is_non_chat_model(m.get("model")):
            continue
        # P6: 已知输出天花板（上游公布或运行时学到）；未知时给 null，客户端可自行判断
        _lim = 0
        try:
            _lim = int(m.get("out_max") or 0) or _outb().limit(g["name"], m["model"])
        except Exception:
            _lim = 0
        out["data"].append({
            "id": m["model"], "object": "model", "owned_by": g["name"],
            "context_window": m.get("ctx", 0),
            "max_output_tokens": _lim or None,
            "capabilities": m.get("capabilities") or EG.derive_capabilities(m.get("model", "")),
        })
    return 200, out

def _status_payload():
    """/status: 暴露各组 key 就绪 + 成员活跃/冷却/nokey 状态 + Requesty 用量 + per-key 统计."""
    groups = []
    for g in EG.active_groups(CFG.get("groups", [])):
        cred_list = build_credential_list(g)
        active = cooled = nokey = 0
        cooled_members = []
        key_stats_detail = []
        key_ready = len(cred_list) > 0
        # 与 build_candidates 保持一致: 禁用成员不计入可用统计
        for m in EG.active_members(g):
            for key_id, key_val, _ in cred_list:
                mk = member_key(g["name"], m["model"], key_id)
                if key_val is None:
                    nokey += 1; continue
                if CD.available(mk):
                    active += 1
                else:
                    cooled += 1
                    cooled_members.append(f"{m['model']}::{key_id}")
                # per-key 统计
                ks = {}
                if KEY_STATS:
                    ks = KEY_STATS.stats.get(mk, {})
                key_stats_detail.append({
                    "id": key_id,
                    "available": CD.available(mk),
                    "total_requests": ks.get("total_requests", 0),
                    "success": ks.get("success", 0),
                    "consecutive_failures": ks.get("consecutive_failures", 0),
                    "status": ks.get("status", "active"),
                })
        _lims = {}
        try:
            _ob = _outb()
            for m in EG.active_members(g):
                _l = _ob.limit(g["name"], m["model"])
                if _l:
                    _lims[m["model"]] = _l
        except Exception:
            _lims = {}
        groups.append({
            "name": g["name"], "key_ready": key_ready,
            "members_total": len(g.get("members", [])),
            "credentials_total": len(cred_list),
            "active": active, "cooled": cooled, "nokey": nokey,
            "cooled_members": cooled_members,
            "key_stats": key_stats_detail,
            # P6: 该组已知输出天花板（只在观测到/上游公布时出现，未知不列）
            "out_limits": _lims,
        })
    rlimit = _requesty_limit()
    used = (rlimit - USG.remaining(rlimit)) if rlimit else 0
    acfg = CFG.get("auto_sync") or {}
    return {
        "service": "free-llm-gateway",
        "pid": os.getpid(),
        "listening": "%s:%s" % (CFG["listen"]["host"], CFG["listen"]["port"]),
        "day": utc_day(),
        "requesty_limit": rlimit,
        "requesty_used": used,
        "groups": groups,
        # 主备域名守卫的运行态: 每个组当前走哪个域名、探测是否通过
        "host_guard": host_guard.snapshot(),
        "auto_sync": {
            "enabled": bool(acfg.get("enabled")),
            "interval_sec": acfg.get("interval_sec"),
            "dry_run": bool(acfg.get("dry_run")),
            "runs": SYNC_STATE.get("runs", 0),
            "last_run": SYNC_STATE.get("last_run"),
            "last_result": SYNC_STATE.get("last_result"),
        },
        "health_check": {
            "enabled": HEALTH_STATE.get("enabled", False),
            "interval_sec": (acfg.get("health_check") or {}).get("interval_sec"),
            "runs": HEALTH_STATE.get("runs", 0),
            "last_run": HEALTH_STATE.get("last_run"),
            "last_result": HEALTH_STATE.get("last_result"),
        },
        "dead_models": dict(list(DEAD_MODELS.items())[:50]),
        "upstream_faults": _fault_stats(),
        "out_budget": _outb().stats(),
        "out_budget_limits": _outb().snapshot(50),
        "key_stats_path": KEY_STATS.path if KEY_STATS else None,
    }

# ---------------------------------------------------------------- HTTP server
# 客户端侧良性异常: 连接被对端中断 / 管道断开 / 读超时 / Win 10053/10054/10061.
# 面板客户端提前断开这类正常行为, 不应刷整段 traceback.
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

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        except Exception as e:
            if _is_benign_conn_exc(e):
                if LOG:
                    LOG.debug("client conn closed (benign): %s", e)
            else:
                if LOG:
                    LOG.exception("request thread error: %r", e)


class Handler(BaseHTTPRequestHandler):
    server_version = "FreeLLMGateway/1.0"

    def log_message(self, *a):
        pass  # 静默默认访问日志, 走自己的 logger

    def send_response(self, code, message=None):
        # 只记第一个响应码: 流式一旦回了 200, 后续中途错误不再改写这个值,
        # 额度结算据此判断"这次请求到底算不算成功"。
        if getattr(self, "_eg_status_first", None) is None:
            self._eg_status_first = code
        return super().send_response(code, message)

    def handle_error(self, request, client_address):
        # 客户端断开 (ConnectionAborted/BrokenPipe) 是常态, 不打印惊悚 traceback
        import sys as _sys
        exc = _sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, BrokenPipeError, OSError)):
            return
        super().handle_error(request, client_address)

    def _send(self, status, obj, headers=None):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            for k, v in (headers or {}).items():
                self.send_header(k, str(v))
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except (ConnectionAbortedError, BrokenPipeError, OSError) as e:
            # 客户端已断开 (取消任务/超时): 回写无意义, 静默忽略, 不崩溃
            if LOG:
                LOG.debug("client gone before response flushed: %r", e)

    # ---------------------------------------------------------------- 路由分发
    # Enhanced (Registry 模式): 端点注册统一收敛到模块级 ROUTER,
    # 这里只做「查表 -> 调用」, 不再有 if/elif endswith 大杂烩。
    def do_GET(self):
        if not gw_core.check_inbound_auth(self, CFG.get("security")):
            return
        fn = ROUTER.dispatch("GET", self.path)
        if fn is None:
            self._send(404, {"error": "not found"})
            return
        try:
            fn(self, {"path": self.path})
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass
        except Exception as e:
            if LOG:
                # 500 之前只回一句 type+msg, 日志里没有栈, 定位只能靠猜。补全栈。
                LOG.exception("unhandled 500 on %s %s", self.command, self.path)
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e)}})

    def do_POST(self):
        if not gw_core.check_inbound_auth(self, CFG.get("security")):
            return
        self._eg_status_first = None  # keep-alive 下同一 handler 会复用, 每次请求重置
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length).decode("utf-8", "replace") if length else ""
        fn = ROUTER.dispatch("POST", self.path)
        if fn is None:
            self._send(404, {"error": "not found"})
            return
        try:
            fn(self, {"path": self.path, "raw": raw})
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass
        except Exception as e:
            if LOG:
                # 500 之前只回一句 type+msg, 日志里没有栈, 定位只能靠猜。补全栈。
                LOG.exception("unhandled 500 on %s %s", self.command, self.path)
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e)}})
        finally:
            # 请求没成功就把每日免费额度的预扣退回去 (novai / freetheai)
            _settle_req_charges(self)

    def _eg_send_ctx(self, rctx):
        """把请求管道的结果写回客户端 (统一附加增强响应头)。"""
        body = rctx.body
        data = (body if isinstance(body, bytes) else
                json.dumps(body, ensure_ascii=False).encode("utf-8"))
        try:
            self.send_response(rctx.status)
            self.send_header("Content-Type", "application/json")
            if getattr(self, "_eg_harness_name", None):
                self.send_header("X-EG-Harness", str(self._eg_harness_name))
            for k, v in (rctx.headers or {}).items():
                self.send_header(k, str(v))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def _eg_send_sse(self, data, headers=None):
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-cache")
            for k, v in (headers or {}).items():
                self.send_header(k, str(v))
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def _handle_stream(self, payload):
        """SSE 流式透传: 选定一个可用成员后, 把上游 SSE 逐行实时转发给 WorkBuddy.
        打开连接前失败可切换下一个成员; 一旦开始写响应头则固定该成员.

        2026-12-06: 支持「上游是 OpenAI SSE, 客户端要 Anthropic SSE」的实时转换。
        此前 Anthropic 流式走的是「先拿完整非流式结果, 再一次性包装成 SSE」,
        客户端要等到整段回答生成完才看到第一个字。现在按块转换, 首字立即下发。
        """
        timeout = CFG.get("stream_timeout_sec", 25)
        _agent_req = bool((payload or {}).get("_eg_harness"))
        if _agent_req:
            payload = dict(payload)
            payload.pop("_eg_harness", None)
        # 输出协议: None=OpenAI 原生透传; "anthropic"=边收边转 Messages SSE
        _out_proto = getattr(self, "_eg_out_proto", None)
        _tr = (EG_PROTO.AnthropicStreamTranslator((payload or {}).get("model") or "auto")
               if _out_proto == "anthropic" else None)
        cooldowns = CFG.get("cooldown_seconds", {})
        rl_cd = cooldowns.get("rate_limited", 60)
        se_cd = cooldowns.get("server_error", 30)
        auth_cd = cooldowns.get("auth_error", 3600)
        timeout_cd = int(cooldowns.get("timeout", max(120, int(se_cd) * 2)) or 120)
        quota_cd = int(cooldowns.get("quota_exhausted", 1800) or 1800)
        candidates = build_candidates()
        attempts_log = []
        # 2026-12-06: 流式路径补上总时限。此前流式没有任何 deadline, 池子真耗尽时
        # 会按 stream_timeout 逐个试完 392 个候选(最坏数小时), 线程被占死。
        _t0_stream = time.monotonic()
        max_req_stream = int(CFG.get("max_request_sec", 180) or 180)
        novai_charged = [False]  # 单次请求内对 NovAI 只记账一次
        freetheai_charged = [False]  # 单次请求内对 FreeTheAI 只记账一次
        # 流式路径同样需要「本请求内整组跳过」的容器 (与 _handle_chat_raw 各自独立)
        ratelimited_groups = set()
        # 上游明确要求等很久(Retry-After 达阈值)时, 本请求内整组跳过。
        # 此前流式只有成员级冷却, 一个 427 成员的组会逐个撞同一堵墙。
        saturated_groups = set()
        fault_groups = {}
        fault_skip_groups = set()
        # Round-robin (streaming path): counter 优先, 否则旧 hash
        _rr_seed2 = (str((payload or {}).get("messages") or "")[:80] + "||" + str((payload or {}).get("model") or "")).encode("utf-8", errors="replace")
        _rr_offset2 = gw_core.rotation_offset(len(candidates), salt="llm:%s" % ((payload or {}).get("model") or ""))
        if _rr_offset2 is None:
            _rr_offset2 = int(hashlib.sha256(_rr_seed2).hexdigest(), 16) % max(len(candidates), 1)
        if _rr_offset2:
            candidates = candidates[_rr_offset2:] + candidates[:_rr_offset2]
        # P14: 流式同样支持 auto 别名 / 点名装不下降级 -> 按 out_max 适配度重排。
        # 流式无 P6 硬筛, too_small 仅垫底不做剔除(best-effort, 与死局兜底同口径)。
        # P16: 流式同样按内容预估 need(只影响选模型, 不改上游 max_tokens)。
        _need_route2 = _route_need(payload)
        _cap2 = CAPROUTE.plan(candidates, (payload or {}).get("model"),
                              _need_route2,
                              hard=bool(_ob_cfg().get("enabled", True)))
        if _cap2["reason"] in ("auto_capability", "output_budget_downgrade"):
            candidates = _cap2["ranked"]
            if LOG:
                LOG.info("capability-route(stream): requested=%s need=%s reason=%s -> %s (prio=%d)",
                         _cap2["requested"] or "(auto)", _cap2["need"], _cap2["reason"],
                         _cap2["selected"] or "-",
                         int(_cap2.get("selected_priority") or 0))
        elif (_cap2.get("auto") and _cap2.get("reason") == "no_budget"
              and int(_cap2.get("selected_priority") or 0) > 0):
            candidates = _cap2["ranked"]
            if LOG:
                LOG.info("capability-route(stream): requested=(auto) need=0 "
                         "reason=group_priority -> %s (prio=%d)",
                         _cap2["selected"] or "-",
                         int(_cap2.get("selected_priority") or 0))
        # 可选: 组声明 pin_exact_on_stream=true 时, 把用户显式指定的模型排到最前。
        # 默认关闭 => 未声明该字段的组, 流式行为与改动前完全一致 (零副作用)。
        # 背景: 流式分支没有非流式那条「user-specified 精确匹配」逻辑, 指定模型会被
        # 轮转出的任意候选接管; 本地部署的模型必须用这个开关钉住。
        _um2 = (payload or {}).get("model")
        if _um2:
            _pin = [m for m in candidates
                    if m.get("model") == _um2
                    and (m.get("_group") or {}).get("pin_exact_on_stream")]
            if _pin:
                _pin_ids = {id(m) for m in _pin}
                candidates = _pin + [m for m in candidates if id(m) not in _pin_ids]
                if LOG:
                    LOG.info("stream-pin: %s pinned first (%d/%d candidates)",
                             _um2, len(_pin), len(candidates))
        # ---- 活动追踪 ----
        _ctx = _chat_context(payload, "chat-stream")
        _aid = ACT.start("chat-stream", _ctx["model"], **_ctx) if ACT else None
        _served = [None]
        for m in candidates:
            g = m["_group"]
            # 凭证池模式下包含 key_id
            mk = member_key(g["name"], m["model"], m.get("_key_id"))
            # 总时限必须先于任何上游请求检查: 否则最后一次尝试可以远超上限
            # (实测 45s 超时 × 4 次 = 207s, 超过 180s 才收尾)。
            if time.monotonic() - _t0_stream > max_req_stream:
                if LOG:
                    LOG.warning("STREAM DEADLINE exceeded (%ds, %d attempts); abandoning",
                                max_req_stream, len(attempts_log))
                if ACT and _aid:
                    ACT.finish_with_keys(_aid, "failed", attempts=attempts_log,
                                         http_status=504,
                                         error="stream exceeded max_request_sec",
                                         attempt_count=len(attempts_log))
                self._send(504, {"error": {
                    "message": "request exceeded max_request_sec=%d" % max_req_stream,
                    "code": "deadline_exceeded"}}, headers={"Retry-After": "5"})
                return
            if g["name"] not in saturated_groups and not CD.available(_sat_key(g["name"])):
                saturated_groups.add(g["name"])
                if LOG:
                    LOG.info("group-cooled %s (saturation recorded by an earlier request)", g["name"])
            if g["name"] in saturated_groups:
                attempts_log.append((mk, "group-saturated (upstream asked a long retry-after)", None))
                continue
            if not CD.available(mk):
                continue
            if g["name"] in ratelimited_groups or g["name"] in fault_skip_groups:
                attempts_log.append((mk, "group-skip (rate-limited/upstream-fault this request)", None))
                continue
            if m["_key"] is None and m["_key"] != "":
                attempts_log.append((mk, "no-key", None)); CD.set(mk, 0, "no key configured"); continue
            if g.get("shared_daily_limit"):
                rem = USG.remaining(g["shared_daily_limit"])
                if rem <= 0:
                    CD.set(mk, rl_cd, "requesty daily limit exhausted"); continue
            if g["name"] == "novai" and not _novai_try_charge(mk, attempts_log, novai_charged):
                continue
            if g["name"] == "freetheai" and not _freetheai_try_charge(mk, attempts_log, freetheai_charged):
                continue
            headers = {"Content-Type": "application/json"}
            headers["User-Agent"] = DEFAULT_UA
            if m["_key"] is not None and m["_key"] != "":
                headers["Authorization"] = f"Bearer {m['_key']}"
            url = g["base_url"].rstrip("/") + "/chat/completions"
            fwd = dict(payload)
            fwd["model"] = m["model"]
            # A5: 流式路径此前不做任何 payload 改写 —— 本地小窗口模型必须在转发前裁剪,
            # 否则 llama-server 直接 400。只对配了 max_prompt_tokens 的组生效。
            _slim_lim = int(g.get("max_prompt_tokens") or 0)
            if _slim_lim > 0:
                _slim_acts = _fit_local_payload(fwd, _slim_lim, agent=_agent_req)
                if LOG and _slim_acts:
                    LOG.info("CTX_FIT(stream) %s limit=%d acts=%s",
                             m["model"], _slim_lim, ",".join(_slim_acts))
                if "tools-required" in _slim_acts:
                    attempts_log.append((mk, "tools-required", None))
                    self._send(400, {"error": {
                        "message": "model %s 的窗口装不下工具声明; 请改用 auto 或缩短上下文"
                                   % m["model"],
                        "type": "invalid_request", "code": "tools_required"}})
                    return
            try:
                data = json.dumps(fwd).encode("utf-8")
                req = urllib.request.Request(url, data=data, headers=headers, method="POST")
                with _group_lock(g["name"]):
                    resp = urllib.request.urlopen(req, timeout=timeout)
            except urllib.error.HTTPError as e:
                b = ""
                try:
                    b = e.read().decode("utf-8", "replace")
                    parsed = json.loads(b)
                except Exception:
                    parsed = {"_raw": b}
                if gw_core.is_quota_error(e.code, b):
                    # 余额/配额头 (403 insufficient_user_quota / 400 Arrearage) 不是"key 无效",
                    # 先用配额档冷, 不要让 is_auth_error 把它按 1 小时鉴权错处理。
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "quota_exhausted")
                    CD.set(mk, quota_cd, f"quota exhausted HTTP{e.code}")
                    _mark_saturation(g, quota_cd, saturated_groups)
                    if quota_ledger:
                        quota_ledger.bump("quota", g["name"])
                elif is_auth_error(e.code):
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "auth_error")
                    CD.set(mk, auth_cd, f"auth {e.code}")
                elif is_rate_limited(e.code, parsed):
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "rate_limited")
                    # P2-7 + P17: Retry-After 优先; 本地默认冷却时按连续次数递进
                    ra = gw_core.get_retry_after(dict(e.headers), rl_cd, parsed)
                    _rsec, _rn = _note_ratelimit_streak(mk, ra, rl_cd)
                    CD.set(mk, _rsec, f"429 HTTP{e.code} x{_rn} -> cool {_rsec}s")
                    # 2026-12-06: 流式此前不做组级饱和, 427 个成员的组会被逐个撞穿。
                    _mark_saturation(g, ra, saturated_groups)
                    # 503 "All providers ... are busy" 这类正文会被 is_rate_limited 的
                    # "rate limit" 命中, 但它其实是"整个渠道都忙", 本请求内直接跳过该组。
                    if re.search(r"all\s+providers|channel_failed|are\s+busy",
                                 json.dumps(parsed, ensure_ascii=False), re.I):
                        ratelimited_groups.add(g["name"])
                elif is_model_not_found(e.code, parsed):
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "model_not_found")
                    CD.set(mk, 86400, f"model_not_found HTTP{e.code} (config error, permanent)")
                    mark_dead(mk, f"model_not_found HTTP{e.code}")
                elif is_model_gone(e.code, parsed):
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "model_gone")
                    CD.set(mk, 86400 * 30, f"model gone HTTP{e.code} (permanent)")
                    mark_dead(mk, f"model-gone HTTP{e.code}")
                elif is_invalid_model(e.code, parsed):
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "invalid_model")
                    CD.set(mk, 86400, f"invalid model HTTP{e.code} (permanent)")
                    mark_dead(mk, f"invalid-model HTTP{e.code}")
                elif is_upstream_routing_fault(e.code, parsed):
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "upstream_fault")
                    _fcd, _fn = _note_upstream_fault(mk)
                    CD.set(mk, _fcd, f"upstream-fault HTTP{e.code} x{_fn}")
                    _note_group_fault(g, fault_groups, fault_skip_groups)
                else:
                    if KEY_STATS:
                        KEY_STATS.record_failure(mk, "other_error")
                    CD.set(mk, se_cd, f"http-{e.code}")
                attempts_log.append((mk, f"http-{e.code}", parsed)); continue
            except Exception as e:
                CD.set(mk, timeout_cd, f"open-failed {e}")
                attempts_log.append((mk, "open-failed", {"_error": str(e)})); continue
            # 打开成功 -> 选定该成员, 流式转发
            if KEY_STATS:
                KEY_STATS.record_success(mk)
            _post_success_cooldown(g, mk)
            _served[0] = mk
            if ACT and _aid:
                ACT.step(_aid, "STREAM 已连接 %s" % mk, status="ok")
            if LOG:
                LOG.info("STREAM via %s", mk)
            # P4 修复: 从写响应头起就把 resp.close 放进 finally, 避免客户端在
            # send_response/end_headers 阶段断连时上游连接泄漏 (此前 try 从循环才开始)。
            try:
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Cache-Control", "no-cache")
                self.send_header("Connection", "close")
                # 已改路由标注: 流式只输出响应头 (不改 SSE 事件流, 保持客户端兼容)
                for _hk, _hv in EG_ROUTE.stream_headers(
                        getattr(self, "_eg_stream_route", None),
                        resolved=m.get("model"), status=200, served_by=mk).items():
                    self.send_header(_hk, _hv)
                if getattr(self, "_eg_harness_name", None):
                    self.send_header("X-EG-Harness", str(self._eg_harness_name))
                self.end_headers()
                if _tr is not None:
                    self.wfile.write(_tr.start())
                    self.wfile.flush()
                for line in resp:
                    if _tr is None:
                        self.wfile.write(line)
                        self.wfile.flush()
                        continue
                    # 只取 data: 行; OpenAI 的 event:/空行 在 Anthropic 侧无意义
                    try:
                        _s = line.decode("utf-8", "replace").strip()
                    except Exception:
                        continue
                    if not _s.startswith("data:"):
                        continue
                    _ds = _s[5:].strip()
                    if not _ds or _ds == "[DONE]":
                        continue
                    try:
                        _obj = json.loads(_ds)
                    except Exception:
                        continue
                    _out = _tr.feed(_obj)
                    if _out:
                        self.wfile.write(_out)
                        self.wfile.flush()
                if _tr is not None:
                    self.wfile.write(_tr.finish())
                    self.wfile.flush()
            except Exception as e:
                try:
                    if _tr is not None:
                        self.wfile.write(_tr._ev("error", {
                            "type": "error", "error": {
                                "type": "api_error",
                                "message": "stream interrupted: %s" % e}}))
                    else:
                        self.wfile.write(("data: " + json.dumps({"error": {"message": f"stream interrupted: {e}"}}) + "\n\n").encode("utf-8"))
                    self.wfile.flush()
                except Exception:
                    pass
            finally:
                try:
                    resp.close()
                except Exception:
                    pass
            if g.get("shared_daily_limit"):
                USG.record()
            if ACT and _aid:
                ACT.finish(_aid, "success", served_by=_served[0], http_status=200)
            return
        if LOG:
            LOG.warning("ALL MEMBERS EXHAUSTED (stream). attempts=%s", attempts_log)
        if ACT and _aid:
            ACT.finish_with_keys(_aid, "failed", attempts=attempts_log,
                                 http_status=429,
                                 error="free-pool exhausted (stream)",
                                 attempt_count=len(attempts_log))
        _hdr429 = dict(EG_ROUTE.stream_headers(
            getattr(self, "_eg_stream_route", None), status=429))
        _hdr429["Retry-After"] = str(_pool_retry_after_sec(candidates))
        self._send(429, {"error": {"message": "free-pool exhausted", "code": "free_pool_exhausted",
                                    "detail": {"attempts": [{"member": a[0], "status": a[1], "body": a[2]} for a in attempts_log],
                                               "retry_after_sec": int(_hdr429["Retry-After"])}}},
                   headers=_hdr429)

def _chat_context(payload, kind="chat"):
    """提取活动追踪要展示的上下文: 模型 / 最后一条用户消息 / 是否流式。"""
    payload = payload or {}
    msgs = payload.get("messages") or []
    prompt = ""
    if msgs:
        last = msgs[-1]
        c = last.get("content") if isinstance(last, dict) else None
        if isinstance(c, str):
            prompt = c
        elif isinstance(c, list):
            prompt = " ".join(
                str(x.get("text", "")) for x in c if isinstance(x, dict))
    return {
        "model": payload.get("model") or "(auto)",
        "prompt": prompt[:300],
        "stream": bool(payload.get("stream")) or kind == "chat-stream",
        "messages": len(msgs),
    }


def _client_alive(handler):
    """探测下游 HTTP 客户端是否仍连着 (长 fallback 链期间及时中止用)。

    返回 False 表示客户端已断开/异常, 网关应立即放弃本轮请求, 避免
    「调用方早已放弃, 网关却还在逐个重试上游」导致活动记录永远 running、worker 被占满。
    """
    if handler is None or getattr(handler, "connection", None) is None:
        return True
    conn = handler.connection
    prev = conn.gettimeout()
    try:
        conn.settimeout(0)
        try:
            chunk = conn.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, socket.timeout):
            return True      # 暂时无数据但连接仍在
        except Exception:
            return False     # RST/其他异常 -> 视为已断开
        return chunk != b""  # 收到 FIN -> recv 返回 b'' -> 客户端已走
    finally:
        try:
            conn.settimeout(prev)
        except Exception:
            pass


def estimate_tokens(payload):
    """粗略估算请求上下文 token 数(无 tokenizer 依赖).

    用于 A1 上下文窗口筛选: 把「请求估算长度」与模型 ctx 比较, 超窗口的模型直接跳过,
    避免把超长请求发给窗口不足的模型导致上游静默截断/400/超时.

    启发式: 拼接 messages 文本, 按字符语种加权 —— CJK 约 1 token/字, 非 CJK 约 4 字符/token.
    偏保守(略高估), 宁可错杀也不漏筛(漏筛会拿到半截回复). 再加 max_tokens 输出预算.
    """
    text = []
    for msg in (payload or {}).get("messages", []) or []:
        c = msg.get("content")
        if isinstance(c, str):
            text.append(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    text.append(part["text"])
    s = "".join(text)
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    non = len(s) - cjk
    est_in = int(cjk * 1.0 + non * 0.25) + 1
    est_out = int((payload or {}).get("max_tokens", 0) or 0)
    return est_in + est_out


def handle_chat(payload, handler=None):
    """包装 _handle_chat_raw: 记录一次完整对话请求的过程, 供控制面板展示。"""
    if ACT is None:
        return _handle_chat_raw(payload, handler)
    ctx = _chat_context(payload)
    aid = ACT.start("chat", ctx["model"], **ctx)
    try:
        # P4 修复: 必须透传 handler, 否则 _client_alive(None) 恒 False,
        # 客户端断连护栏形同虚设 (请求会继续在 fallback 链空转到耗尽)。
        status, body, mk = _handle_chat_raw(payload, handler)
    except Exception as e:
        ACT.finish(aid, "failed", error="%s: %s" % (type(e).__name__, e))
        raise
    err = None
    if status != 200 and isinstance(body, dict):
        e0 = body.get("error")
        err = e0.get("message") if isinstance(e0, dict) else str(e0)
    usage = None
    if isinstance(body, dict) and isinstance(body.get("usage"), dict):
        usage = body["usage"]
    # 用 finish_with_keys: 成功记 served_by, 失败从 error.detail.attempts 提取 tried_keys
    _attempts = None
    if status != 200 and isinstance(body, dict):
        _e = body.get("error")
        if isinstance(_e, dict):
            _det = _e.get("detail")
            if isinstance(_det, dict):
                _attempts = _det.get("attempts")
    ACT.finish_with_keys(aid, "success" if status == 200 else "failed",
                         attempts=_attempts, http_status=status,
                         served_by=mk, error=err, usage=usage)
    return status, body, mk


def _continuation_run(payload, handler, cfg):
    """P15: 长输出续写拼接。

    每轮在单模型 out_max 可承接的预算内发一次正常 chat 请求（复用 _handle_chat_raw
    的全部护栏：冷却/限速/输出预算/客户端失联），拿到 finish_reason=length 就把
    已生成文本作为 assistant 消息回填、追加续写指令进下一轮，字符串拼接后一次
    200 返回。中间截断绝不写缓存（调用方会强制 X-EG-NoCache 语义）。
    """
    _t0 = time.monotonic()
    _need = int((payload or {}).get("max_tokens", 0) or 0)
    _cands = _long_candidates()
    _budget = CONT.round_budget(_cands, _need, cfg)
    # 预算放大上限: 不超过候选池最大 out_max（避免放大后撞 P14 死局），
    # 也不超过调用方声明的总需求。未知 out_max 时按需求放行。
    _cap_max = max([int(m.get("out_max", 0) or 0) for m in _cands] or [0])
    _grow_limit = min(_need or _cap_max, _cap_max) if _cap_max > 0 else (_need or _budget)
    _partials, _usages = [], []
    _last_body, _last_mk = None, None
    _rounds, _restarts, _generated = 0, 0, 0
    _max_rounds = int(cfg.get("max_rounds", CONT.DEFAULT_MAX_ROUNDS))
    _max_seconds = int(cfg.get("max_seconds", CONT.DEFAULT_MAX_SECONDS))
    _last_finish = "stop"
    _first_error = None

    while _rounds < _max_rounds:
        if time.monotonic() - _t0 > _max_seconds:
            if LOG:
                LOG.warning("long-output: deadline %.0fs reached after %d rounds",
                            _max_seconds, _rounds)
            break
        _remain = max(1, _need - _generated) if _need else _budget
        _round_max = max(1, min(_budget, _remain))
        _rp = dict(payload)
        _rp.pop("_eg_long", None)
        _rp.pop("long_output", None)
        _rp["stream"] = False
        _rp["messages"] = CONT.build_messages(payload.get("messages"), _partials, cfg)
        _grow = 0
        while True:
            # reasoning 模型会把预算全花在思考上导致 content 空 —— 放大预算重试同一轮，
            # 上限是候选池最大 out_max，绝不放宽到撞 P14 死局。
            _rp["max_tokens"] = _round_max
            _st, _body, _mk = handle_chat(_rp, handler)
            _last_mk = _mk
            if _st != 200:
                if _first_error is None:
                    _first_error = (_st, _body)
                if LOG:
                    LOG.warning("long-output: round %d failed HTTP%s", _rounds + 1, _st)
                break
            _chunk, _finish, _usage = CONT.extract(_body)
            _last_body = _body
            _rt = CONT.reasoning_tokens_of(_body)
            if LOG:
                LOG.info("long-output: round %d try=%d budget=%d finish=%s chunk_len=%d "
                         "tokens=%s reasoning=%d",
                         _rounds + 1, _grow + 1, _round_max, _finish, len(_chunk),
                         (_usage or {}).get("completion_tokens"), _rt)
            if _chunk or _rt <= 0 or _grow >= 2 or _round_max >= _grow_limit:
                break
            _grow += 1
            _round_max = max(_round_max * 2, _round_max + _rt + 128)
            _round_max = min(_round_max, _grow_limit)
            if LOG:
                LOG.info("long-output: round %d reasoning consumed all budget, "
                         "retry with budget=%d", _rounds + 1, _round_max)
        if _st != 200:
            break
        if not _chunk:
            if LOG:
                LOG.warning("long-output: round %d empty content (reasoning=%d), stop",
                            _rounds + 1, _rt)
            break
        if CONT.looks_like_restart("".join(_partials), _chunk):
            _restarts += 1
            if LOG:
                LOG.warning("long-output: round %d looks like restart (x%d)", _rounds + 1, _restarts)
            if _restarts >= 2:
                break
        _partials.append(_chunk)
        if _usage:
            _usages.append(_usage)
            try:
                _generated += int(_usage.get("completion_tokens", 0) or 0)
            except (TypeError, ValueError):
                pass
        _rounds += 1
        _last_finish = _finish
        _deadline_ok = (time.monotonic() - _t0) < _max_seconds
        if not CONT.should_continue(_finish, _chunk, _rounds, cfg, _deadline_ok):
            break

    _merged = "".join(_partials)
    if not _merged:
        if _first_error is not None:
            return _first_error
        return 502, {"error": {
            "message": "long output produced no content", "code": "long_output_empty"}}
    _usage_all = CONT.merge_usage(_usages)
    _meta = {
        "rounds": _rounds, "budget": _budget, "requested_tokens": _need,
        "completion_tokens": _usage_all.get("completion_tokens", 0),
        "merged": True, "complete": str(_last_finish).lower() != "length",
        "restarts": _restarts,
        "elapsed_ms": int((time.monotonic() - _t0) * 1000),
        "served_by": _last_mk,
    }
    if LOG:
        LOG.info("long-output: merged %d round(s), %d chars, %d tokens, complete=%s",
                 _rounds, len(_merged), _meta["completion_tokens"], _meta["complete"])
    return 200, CONT.make_body(_last_body, _merged, _usage_all, _meta)


def _long_candidates():
    """续写预算用的候选快照；失败时返回空列表（回落保守预算）。"""
    try:
        return build_candidates()
    except Exception:
        return []


def migrate_credentials_in_config():
    """迁移旧 config 中的 api_key_env → credentials (原地修改 CFG)."""
    changed = False
    for g in CFG.get("groups", []):
        if crypto_dpapi.migrate_legacy_credentials(g):
            changed = True
    if changed:
        save_cfg_atomic(CFG, backup=True, max_backups=5)
        if LOG:
            LOG.info("凭证池迁移完成, 已保存新配置")
    return changed

def _set_console_title(t):
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW(t)
    except Exception:
        pass


def main():
    global USG, LOG, KEY_STATS
    load_config()
    # 控制台身份横幅: 每次进程启动 (含崩溃自重启) 都打印, 便于从多个黑框里分辨谁是谁
    host = CFG["listen"]["host"]; port = CFG["listen"]["port"]
    print("=" * 64)
    print("  LLM 网关  (free-llm-gateway)")
    print("  端口 : %s:%s" % (host, port))
    print("  角色 : 文本对话 / 推理 / 流式生成 (OpenAI 兼容)")
    print("  PID  : %d" % os.getpid())
    print("  时间 : %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print("  配置 : gateway-config.json (%d 组)" % len(CFG.get("groups", [])))
    print("=" * 64)
    _set_console_title("LLM 网关 · 端口 %s · 对话/推理/流式" % port)
    # 凭证池迁移: 旧 config 的 api_key_env 自动升级为 credentials
    migrate_credentials_in_config()
    # 重新加载 (确保 CFG 已是最新)
    load_config()
    LOG = _init_log()
    # 主备域名守卫: 组上配了 base_urls 才生效 (agnes 国际站主/备两域名)。
    # 只改内存里的 base_url, 不写回配置文件, 避免把一次临时故障固化成本机配置差异。
    try:
        host_guard.set_logger(LOG.info)
        host_guard.apply_all(CFG)
        host_guard.start_watcher(lambda: CFG)
    except Exception as _e:
        print("[host_guard] 初始化跳过: %r" % (_e,))
    USG = UsageState(CFG.get("usage_state_path", os.path.join(BASE_DIR, "usage-state.json")))
    # P0-1: 初始化 per-key 统计
    KEY_STATS = KeyStats(os.path.join(BASE_DIR, "key-stats.json"))
    LOG.info("key-stats loaded from %s, entries=%d", KEY_STATS.path, len(KEY_STATS.stats))

    host = CFG["listen"]["host"]; port = CFG["listen"]["port"]
    # 入站安全: 绑定地址校验 + 迁移告警
    _sec = CFG.get("security") or {}
    _ok, _reason = gw_core.validate_bind_host(host)
    if not _ok:
        LOG.error("安全: 拒绝绑定 %s:%s —— %s", host, port, _reason)
        print("[安全] 拒绝绑定 %s:%s —— %s" % (host, port, _reason))
        sys.exit(1)
    if not gw_core.is_loopback_host(host) and not (_sec.get("inbound_auth") or {}).get("enabled"):
        LOG.warning("安全告警: 网关绑定到非环回地址 %s 但未启用 inbound_auth, 同网设备可无密钥调用!", host)
        print("[安全告警] 网关绑定 %s 但未启用入站鉴权; 建议配置 security.inbound_auth 或改回 127.0.0.1" % host)
    # 单实例守护: 杀掉同端口旧进程, 避免双实例抢当前端口
    enforce_single_instance(host, port)
    write_pid()

    # 启动自检: 各组成员 + 凭证池状态
    for g in CFG["groups"]:
        cred_list = build_credential_list(g)
        LOG.info("group=%s credentials=%d members=%d base=%s",
                 g["name"], len(cred_list), len(g.get("members", [])), g["base_url"])
        for cid, cval, _ in cred_list:
            LOG.info("  credential: id=%s available=%s", cid, bool(cval))
    # P1: 各组活跃/冷却成员摘要
    member_status_summary()

    # 自动同步线程: 定期向上游拉最新模型清单, 自动增删成员
    load_dead_models()
    start_auto_sync_thread()
    # 健康巡检线程: 定期复查已启用成员是否仍然免费可用 (发现"变收费/额度耗尽/下线")
    start_health_check_thread()

    # P1: Requesty 当日用量预警
    rlimit = _requesty_limit()
    if rlimit:
        rem = USG.remaining(rlimit)
        pct = int((1 - rem / rlimit) * 100)
        if pct >= 80:
            LOG.warning("Requesty daily usage HIGH: %d/%d (%d%%)", rlimit - rem, rlimit, pct)
        else:
            LOG.info("Requesty daily usage: %d/%d (%d%%)", rlimit - rem, rlimit, pct)
    # LAN 中继 (可选): 核心只绑环回, 跨机访问由中继承接
    _lan = (_sec.get("lan") or {})
    if _lan.get("enabled"):
        try:
            from lan_relay import start_relay
            start_relay(_lan, core_port=port, log=LOG)
        except Exception as _e:
            LOG.error("LAN 中继启动失败: %s", _e)
    # 监督循环: serve_forever 若被未捕获异常打断, 无限自动重启 (自愈)
    attempt = 0
    while True:
        attempt += 1
        try:
            srv = RobustServer((host, port), Handler)
            LOG.info("free-llm-gateway listening on http://%s:%s/v1  (day=%s requesty_used=%d/%s)",
                     host, port, utc_day(), USG.count, _requesty_limit())
            srv.serve_forever()
        except KeyboardInterrupt:
            LOG.info("free-llm-gateway interrupted by user, shutting down")
            break
        except Exception as e:
            LOG.error("serve_forever crashed on attempt %d: %r, retry in 3s", attempt, e)
            time.sleep(3)

def member_status_summary():
    """启动/每请求时打印各组成员状态摘要 (凭证池模式)."""
    lines = []
    for g in CFG.get("groups", []):
        cred_list = build_credential_list(g)
        active = cooled = nokey = 0
        key_ready = len(cred_list) > 0
        for m in g.get("members", []):
            for key_id, key_val, _ in cred_list:
                mk = member_key(g["name"], m["model"], key_id)
                if key_val is None:
                    nokey += 1; continue
                if CD.available(mk):
                    active += 1
                else:
                    cooled += 1
        lines.append("group=%s credentials=%d active=%d cooled=%d nokey=%d key_ready=%s"
                     % (g["name"], len(cred_list), active, cooled, nokey, bool(key_ready)))
    if LOG:
        LOG.info("member-summary: %s", "; ".join(lines))
    return lines

def _requesty_limit():
    for g in CFG.get("groups", []):
        if g.get("name") == "requesty" and g.get("shared_daily_limit"):
            return g["shared_daily_limit"]
    return 0

_WARNED_USAGE = {"flag": False}
def _warn_if_requesty_high():
    """运行时: Requesty 用量 >=80% 只警告一次, 避免刷屏."""
    rlimit = _requesty_limit()
    if not rlimit or not LOG:
        return
    used = rlimit - USG.remaining(rlimit)
    pct = int(used / rlimit * 100)
    if pct >= 80 and not _WARNED_USAGE["flag"]:
        LOG.warning("Requesty daily usage HIGH: %d/%d (%d%%) - consider switching to paid model", used, rlimit, pct)
        _WARNED_USAGE["flag"] = True

def write_pid():
    try:
        with open(PID_PATH, "w") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass

def _kill_by_port(host, port):
    """Windows: 找监听该端口的进程并 taskkill (单实例守护, 兜底旧版本无 PID 文件的情况)."""
    if os.name != "nt":
        return
    import subprocess
    try:
        # 必须带 timeout: 受限环境下 netstat 可能永不返回, 会把整个启动流程拖死
        out = subprocess.check_output(
            ["netstat", "-ano", "-p", "TCP"],
            stderr=subprocess.STDOUT, timeout=10).decode("utf-8", "replace")
        for line in out.splitlines():
            if "LISTENING" not in line:
                continue
            parts = line.split()
            # 形如 TCP 127.0.0.1:<port> 0.0.0.0:0 LISTENING 1234
            if not parts:
                continue
            local = parts[1] if len(parts) > 1 else ""
            if local.endswith(":%d" % port) or local.endswith("]:%d" % port):
                pid = parts[-1]
                if pid.isdigit() and int(pid) != os.getpid():
                    try:
                        subprocess.check_output(
                            ["taskkill", "/F", "/PID", pid],
                            stderr=subprocess.STDOUT, timeout=10)
                        if LOG:
                            LOG.info("killed stale listener pid=%s on port %d", pid, port)
                    except Exception as ex:
                        if LOG:
                            LOG.info("failed to kill listener pid=%s: %s", pid, ex)
    except Exception as ex:
        if LOG:
            LOG.info("port-scan kill failed: %s", ex)

def enforce_single_instance(host, port):
    """单实例守护: 先按 PID 文件 kill, 再按端口兜底 kill, 最后清 PID 文件."""
    # 1) 旧 PID 文件
    try:
        txt = open(PID_PATH, "r").read().strip()
        pid = int(txt) if txt.isdigit() else 0
        if pid and pid != os.getpid():
            import subprocess
            try:
                subprocess.check_output(["taskkill", "/F", "/PID", str(pid)],
                                        stderr=subprocess.STDOUT, timeout=10)
                if LOG:
                    LOG.info("killed stale gateway.pid=%s", pid)
            except Exception:
                pass
    except Exception:
        pass
    # 2) 端口兜底 (覆盖无 PID 文件的旧进程)
    _kill_by_port(host, port)
    # 3) 清掉旧 PID 文件, 稍后写新的
    try:
        os.remove(PID_PATH)
    except Exception:
        pass

def _daemon_launch():
    """Windows: 用 CREATE_NEW_PROCESS_GROUP | CREATE_NEW_CONSOLE 让子进程拥有
    独立控制台+独立进程组, 彻底脱离调用方 shell 的进程树, 父 shell 退出后仍存活."""
    import subprocess, time, socket
    if os.name != "nt":
        main()
        return
    py = sys.executable
    here = os.path.abspath(__file__)
    # 注入 key (Requesty 从 env.local.bat 读, 命令行不出现明文)
    env = dict(os.environ)
    try:
        for _p in (os.path.join(BASE_DIR, "env.local.bat"),
                   os.path.join(BASE_DIR, "..", "shared", "env.local.bat")):
            if not os.path.exists(_p):
                continue
            txt = open(_p, encoding="utf-8", errors="ignore").read()
            m = re.search(r"REQUESTY_API_KEY=([^\r\n]+)", txt)
            if m:
                env["REQUESTY_API_KEY"] = m.group(1).strip()
                break
    except Exception:
        pass
    # CREATE_NEW_CONSOLE=0x00000010  CREATE_BREAKAWAY_FROM_JOB=0x01000000
    # CREATE_BREAKAWAY_FROM_JOB 让子进程脱离父进程所属 job, 不被沙箱 job 回收
    BREAKAWAY = 0x01000000
    NEW_CONSOLE = 0x00000010
    flags = BREAKAWAY | NEW_CONSOLE
    p = subprocess.Popen(
        [py, here, "--serve"],
        env=env,
        stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags,
    )
    pid = p.pid
    # 等子进程监听端口
    for _ in range(24):
        time.sleep(0.5)
        s = socket.socket(); s.settimeout(1)
        try:
            s.connect((CFG["listen"]["host"], CFG["listen"]["port"]))
            s.close()
            print(f"[free-llm-gateway] 常驻已启动, pid={pid}, 端口={CFG['listen']['port']} (独立控制台, 不随本 shell 退出)")
            return pid
        except Exception:
            s.close()
    print(f"[free-llm-gateway] pid={pid} 已起但端口 7s 内未就绪, 查 gateway.log")
    return pid

# ============================================================================
# Enhanced Gateways · 端点注册表 + 可插拔请求管道
#   Registry                       : ROUTER 取代 do_GET/do_POST 里的 if/elif
#   Chain of Responsibility /
#   Strategy / Template Method     : core.middleware.Pipeline
#   Adapter                        : core.protocols (OpenAI/Anthropic/Gemini/Ollama)
#   Decorator + Repository         : core.cache 响应缓存
#   Strategy + Mediator            : core.fusion 多模型融合
#   Observer                       : core.events 事件总线
# 业务内核 handle_chat / _handle_chat_raw / _handle_stream 完全保持原样。
# ============================================================================
ROUTER = Router("llm")


def _eg_available_models():
    """
    Fusion 的候选池: 复用网关自己的 build_candidates() 排序 (能力序),
    并过滤掉「已冷却 / 无凭证」的成员 —— 避免扇出撞到冷门或失效模型。
    """
    try:
        out = []
        for m in build_candidates():
            g = m.get("_group") or {}
            gname, model = g.get("name", ""), m.get("model", "")
            kid = m.get("_key_id")
            if not model or m.get("_key") in (None, ""):
                continue
            if not CD.available(member_key(gname, model, kid)):
                continue
            out.append({"group": gname, "model": model})
        return out
    except Exception:
        return []


def _eg_route_snapshot():
    """路由审计的输入快照: 组/成员配置 + 历史失效名单 (与候选池同源)。"""
    try:
        dead = {parts[1] for k in globals().get("DEAD_MODELS", {})
                for parts in [str(k).split("::")] if len(parts) >= 2}
    except Exception:
        dead = set()
    return {"groups": CFG.get("groups", []), "default_model": None,
            "dead_models": dead}


def _eg_invoke(model, payload):
    """Strategy: 一次非流式上游调用, 复用经过验证的业务内核 handle_chat。

    P15: 若请求带 _eg_long 内部标记，改走多轮续写拼接；标记在发往上游前剥离。
    """
    p = dict(payload)
    p["model"] = model
    p.pop("_eg_protocol", None)
    p["stream"] = False
    _long_cfg = p.pop("_eg_long", None)
    if _long_cfg:
        return _continuation_run(p, None, _long_cfg)
    st, body, via = handle_chat(p, None)
    # 上报「实际服务者」给当前请求的路由审计上下文 (Fusion 子线程自动忽略)
    EG_ROUTE.report_via(via)
    return st, body


def _eg_chat_route(h, ctx):
    """所有 chat 类 POST 的统一入口 (协议适配 -> 缓存 -> Fusion -> 上游 -> 回写)。"""
    raw = ctx.get("raw", "")
    try:
        payload = json.loads(raw) if raw else {}
    except Exception:
        h._send(400, {"error": {"message": "invalid json body"}})
        return
    if not isinstance(payload, dict):
        h._send(400, {"error": {"message": "invalid json body"}})
        return
    proto = EG_PROTO.detect_protocol(ctx["path"])
    # 客户端识别 (harness): 此前 core/harnesses 整套代码从未接入主流程。
    # 这里只用它的两件事: ① 响应头标注 X-EG-Harness; ② 给编码 agent 打开
    # "工具被压缩策略丢掉时必须明确报错" 的开关。识别不出就按普通客户端走。
    _hname = None
    try:
        _hobj = EG_HARNESS.detect(headers=h.headers, payload=payload, path=ctx["path"])
        if _hobj is not None:
            _hname = _hobj.name
    except Exception:
        _hname = None
    h._eg_harness_name = _hname
    if _hname:
        payload = dict(payload)
        payload["_eg_harness"] = _hname
    # 原生 OpenAI 流式: 保持原有 SSE 逐行透传行为 (行为等价), 只附加路由审计响应头
    if proto == "openai" and payload.get("stream"):
        h._eg_stream_route = EG_ROUTE.inspect(
            payload.get("model"), CFG.get("groups", []),
            dead_models=_eg_route_snapshot()["dead_models"])
        h._handle_stream(payload)
        return
    # Anthropic 流式: 协议转成 OpenAI 后走同一条流式转发, 边收边转成 Messages
    # 事件。此前是「先整段生成完, 再一次性包成 SSE」, 首字延迟等于全文生成时间。
    if proto == "anthropic" and payload.get("stream"):
        _ap = EG_PROTO.to_openai(payload, "anthropic", ctx["path"])
        _ap.pop("_eg_protocol", None)
        if _hname:
            _ap["_eg_harness"] = _hname
        h._eg_out_proto = "anthropic"
        h._eg_stream_route = EG_ROUTE.inspect(
            _ap.get("model"), CFG.get("groups", []),
            dead_models=_eg_route_snapshot()["dead_models"])
        h._handle_stream(_ap)
        return
    # P15: 长输出续写拼接 —— 仅 OpenAI 非流式路径支持；流式/其他协议走原路径，
    # 避免把 SSE 逐行透传语义和多轮合并混在一起。
    _long_cfg = CONT.parse(payload, h.headers) if proto == "openai" else None
    if _long_cfg:
        payload = dict(payload)
        payload["_eg_long"] = _long_cfg
    rctx = RequestContext("POST", ctx["path"], raw, payload,
                          component="llm", handler=h)
    # 客户端可显式要求「本次别读缓存也别写缓存」: X-EG-NoCache: 1
    # 场景: 调用方拿到无法解析的响应要重试 —— 缓存会把同一份坏答案原样发回,
    # 于是 3 次重试字节级完全相同, 看起来像"模型很稳定地给错", 实际是根本没重发。
    # P15: 长输出续写的中间截断/合并结果一律不缓存（中间结果本就是半截）。
    _nc = str(h.headers.get("X-EG-NoCache") or "").strip().lower()
    rctx.meta["no_cache"] = _nc in ("1", "true", "yes", "on") or bool(_long_cfg)
    pipe = get_pipeline("llm", available_fn=_eg_available_models,
                        route_fn=_eg_route_snapshot)
    pipe.run(rctx, _eg_invoke)
    # 2026-12-06: 429/504 补 Retry-After 头。客户端(Claude Code / Cline / WorkBuddy)
    # 靠这个头退避; 以前只有 body 里的说明, 它们会立刻重试, 把拥塞放大一圈。
    try:
        if int(getattr(rctx, "status", 200) or 200) in (429, 504) and isinstance(rctx.body, dict):
            _ra = ((rctx.body.get("error") or {}).get("retry_after_sec"))
            if _ra:
                rctx.headers.setdefault("Retry-After", str(max(1, int(_ra))))
    except Exception:
        pass
    # Anthropic 流式: 用非流式结果包装成 Messages SSE 事件序列
    if proto == "anthropic" and payload.get("stream"):
        h._eg_send_sse(EG_PROTO.anthropic_sse(rctx.body, rctx.model),
                       headers=rctx.headers)
        return
    # Responses 流式 (Codex stream=true): 包装成 Responses API SSE 事件序列。
    # 此前该分支缺失 -> Codex 收到 application/json 而非 text/event-stream, 解析失败。
    if proto == "responses" and payload.get("stream"):
        h._eg_send_sse(EG_PROTO.responses_sse(rctx.body, rctx.model),
                       headers=rctx.headers)
        return
    # P15: 把续写元数据回写给调用方（轮数/合并 token/是否自然收尾）
    if _long_cfg and isinstance(rctx.body, dict):
        _hv = CONT.meta_header(rctx.body.get("_eg_long"))
        if _hv:
            rctx.headers.setdefault("X-EG-Long-Output", _hv)
    h._eg_send_ctx(rctx)


def _eg_json_body(ctx, default=None):
    raw = ctx.get("raw", "")
    try:
        return json.loads(raw) if raw else (default or {})
    except Exception:
        return default or {}


# ---------------------------------------------------------------- POST 路由
# catch-all 最先注册; dispatch 为「后注册优先」, 因此具体端点会先命中。
ROUTER.post("")(_eg_chat_route)
ROUTER.post("/v1/messages")(_eg_chat_route)
ROUTER.post("/api/chat", "/api/generate")(_eg_chat_route)
ROUTER.post(":generateContent")(_eg_chat_route)


@ROUTER.post("/admin/settings")
def _eg_admin_settings_post(h, ctx):
    """热更新: 控制面板保存配置后 POST 本端点, 立即刷新内存配置。
      * retry_configs : 刷新内存重试配置(独立全局, 立即生效)
      * reload_config : 重新读磁盘配置(组/成员/密钥/端点), 密钥走磁盘 ENC[...]
                        密文由 build_credential_list 实时解密, 不经 HTTP 明文传输。
    失败返回 ok=false 让 server.py 退回重启兜底。
    """
    body = _eg_json_body(ctx)
    reloaded = False
    if body.get("reload_config"):
        try:
            load_config()
            # P6: output_budget 的 enabled/path 可能变了 -> 重建观测库单例
            reset_outb()
            reloaded = True
        except Exception as e:
            h._send(500, {"ok": False, "component": "llm",
                          "error": "reload failed: %s" % e})
            return
    items = body.get("retry_configs") or []
    updated = []
    for it in items:
        if not isinstance(it, dict) or not it.get("group"):
            continue
        try:
            update_retry_config_for_group(
                it["group"], bool(it.get("enabled")),
                it.get("budget_sec"), it.get("max_retries"), it.get("interval"))
            updated.append(it["group"])
        except Exception:
            continue
    h._send(200, {"ok": True, "component": "llm",
                  "updated": updated, "reloaded": reloaded})


@ROUTER.post("/admin/sync")
def _eg_admin_sync_post(h, ctx):
    payload = _eg_json_body(ctx)
    h._send(200, run_auto_sync("manual", force_dry_run=bool(payload.get("dry_run"))))


@ROUTER.post("/admin/probe-model")
def _eg_admin_probe_model(h, ctx):
    """单模型连通性自检 (面板「测试」按钮用)。

    发 1 个 max_tokens=1 的极小请求, 只回答一个问题: 这个模型现在能不能通。
    刻意不做 fallback、不进冷却、不改配置 —— 纯观测, 保证按钮是零副作用的。
    返回 kind 与失败类型: FREE/NOACCESS/PAID/UNSUPPORTED/GONE/RATELIMIT/QUOTA/TIMEOUT/ERROR。
    """
    body = _eg_json_body(ctx)
    group_name = str(body.get("group") or "").strip()
    model = str(body.get("model") or "").strip()
    if not group_name or not model:
        h._send(400, {"ok": False, "error": "group 和 model 都必须提供"})
        return
    g = next((x for x in CFG.get("groups", []) if x.get("name") == group_name), None)
    if g is None:
        h._send(404, {"ok": False, "error": "找不到组: %s" % group_name})
        return
    member = next((m for m in (g.get("members") or []) if m.get("model") == model), None)
    if member is None:
        h._send(404, {"ok": False, "error": "组 %s 里没有模型 %s" % (group_name, model)})
        return

    try:
        probe_to = int(body.get("timeout_sec") or 0)
    except (TypeError, ValueError):
        probe_to = 0
    timeout = probe_to if probe_to > 0 else int(g.get("request_timeout_sec",
                                                     CFG.get("request_timeout_sec", 45)))
    timeout = max(5, min(timeout, 120))
    deadline = timeout + 15

    # 探测实际会用哪把 key (与 chat 请求同一套凭证解析, 取队首)
    key_label = ""
    try:
        creds = build_credential_list(g)
        if creds:
            key_label = member_key(group_name, model, creds[0][0])
    except Exception:
        key_label = ""

    t0 = time.time()
    try:
        kind, detail, status = _probe_member_detail(g, model, timeout=timeout,
                                                    deadline_sec=deadline)
    except Exception as e:  # noqa: BLE001
        kind, detail, status = "ERROR", "probe exception: %r" % (e,), 0
    ms = int((time.time() - t0) * 1000)

    dead_key = model_dead_key(member_key(group_name, model))
    h._send(200, {
        "ok": kind == "FREE",
        "group": group_name,
        "model": model,
        "kind": kind,
        "detail": detail,
        "status": status,
        "ms": ms,
        "key": key_label,
        "timeout_sec": timeout,
        "dead": dead_key in DEAD_MODELS,
    })


@ROUTER.post("/admin/reset")
def _eg_admin_reset_post(h, ctx):
    # P1-5: 重置冷却或统计 (逻辑原样迁移)
    body = _eg_json_body(ctx)
    if not isinstance(body, dict) or not body:
        h._send(400, {"error": "invalid json"})
        return
    target = body.get("target")
    scope = body.get("scope", "cooldown")
    if not target:
        h._send(400, {"error": "target required"})
        return
    reset_count = 0
    if "::" in target:
        mk = target
        if scope in ("cooldown", "all"):
            CD.until.pop(mk, None)
            CD.reason.pop(mk, None)
            reset_count += 1
        if scope in ("stats", "all") and KEY_STATS:
            KEY_STATS.stats.pop(mk, None)
            KEY_STATS._save()
            reset_count += 1
    else:
        for g in CFG.get("groups", []):
            if g["name"] == target:
                cred_list = build_credential_list(g)
                for m in g.get("members", []):
                    for kid, _, _ in cred_list:
                        mk = member_key(g["name"], m["model"], kid)
                        if scope in ("cooldown", "all"):
                            CD.until.pop(mk, None)
                            CD.reason.pop(mk, None)
                        if scope in ("stats", "all") and KEY_STATS:
                            KEY_STATS.stats.pop(mk, None)
                reset_count += 1
    h._send(200, {"reset_count": reset_count, "target": target, "scope": scope})


@ROUTER.post("/admin/cache")
def _eg_admin_cache_post(h, ctx):
    body = _eg_json_body(ctx)
    action = body.get("action", "clear")
    cache = get_cache("llm")
    if action == "clear":
        cache.clear()
        h._send(200, {"ok": True, "action": "clear", "stats": cache.stats()})
    elif action == "stats":
        h._send(200, cache.stats())
    else:
        h._send(400, {"error": "action must be clear|stats"})


# ---------------------------------------------------------------- GET 路由
@ROUTER.get("/models")
def _eg_get_models(h, ctx):
    status, body = handle_models()
    h._send(status, body)


@ROUTER.get("/healthz", "/", exact=True)
def _eg_get_health(h, ctx):
    h._send(200, EG.health_payload("llm", ROUTER, {
        "service": "enhanced-llm-gateway",
        "day": utc_day(),
        "requesty_used": USG.count if USG else 0,
    }))


@ROUTER.get("/status")
def _eg_get_status(h, ctx):
    h._send(200, _status_payload())


@ROUTER.get("/activity")
def _eg_get_activity(h, ctx):
    h._send(200, ACT.snapshot() if ACT is not None else
            {"service": "enhanced-llm-gateway", "running": [],
             "recent": [], "counters": {}})


@ROUTER.get("/admin/sync")
def _eg_get_sync(h, ctx):
    h._send(200, run_auto_sync("manual"))


@ROUTER.get("/admin/streaks")
def _eg_get_streaks(h, ctx):
    """P16: 暴露超时/未知 4xx 递进计数 (诊断用)。"""
    h._send(200, _p16_stats())


@ROUTER.get("/admin/health")
def _eg_get_health_check(h, ctx):
    h._send(200, run_health_check("manual"))


@ROUTER.get("/admin/keys")
def _eg_get_keys(h, ctx):
    # P1-4 + P2-8: 所有 key 的详细统计 + 健康分 (逻辑原样迁移)
    result = {"keys": {}}
    if KEY_STATS:
        for mk, stats in KEY_STATS.get_all().items():
            parts = mk.split("::")
            gname = parts[0] if len(parts) > 0 else "unknown"
            mid = parts[1] if len(parts) > 1 else "unknown"
            kid = parts[2] if len(parts) > 2 else "default"
            total = stats.get("total_requests", 0)
            success = stats.get("success", 0)
            detail = dict(stats)
            detail["health_score"] = KEY_STATS.get_health_score(mk)
            detail["success_rate"] = f"{success/total*100:.1f}%" if total > 0 else "N/A"
            result["keys"].setdefault(gname, {"members": {}})
            result["keys"][gname]["members"].setdefault(mid, {"credentials": {}})
            result["keys"][gname]["members"][mid]["credentials"][kid] = detail
    h._send(200, result)


@ROUTER.get("/admin/cache")
def _eg_get_cache(h, ctx):
    h._send(200, get_cache("llm").stats())


@ROUTER.get("/admin/routes")
def _eg_get_routes(h, ctx):
    h._send(200, {"service": "enhanced-llm-gateway", "routes": ROUTER.table()})


@ROUTER.get("/admin/enhanced")
def _eg_get_enhanced(h, ctx):
    h._send(200, {
        "core_version": EG.__version__,
        "ports": EG.cfg().resolve_all_ports(),
        "cache": get_cache("llm").stats(),
        "fusion": EG.cfg().fusion_cfg(),
        "protocols": {k: EG.cfg().protocol_enabled(k)
                      for k in ("anthropic", "gemini", "ollama")},
        "events": EG.BUS.counters(),
        "recent_events": EG.BUS.history(30),
        "route_audit": EG.cfg().route_audit_cfg(),
        "recent_route_changes": EG_ROUTE.recent(20),
    })


@ROUTER.get("/api/tags")
def _eg_get_ollama_tags(h, ctx):
    _, body = handle_models()
    h._send(200, EG_PROTO.openai_to_ollama_tags(body))


if __name__ == "__main__":
    if "--daemon" in sys.argv:
        _daemon_launch()
    else:
        main()
