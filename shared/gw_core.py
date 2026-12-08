#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gw_core - 图片/视频网关公共核心
================================
从 free_llm_gateway.py 抽取的通用能力, 被 image-gateway.py 与
video-gateway.py 共用, 保证「架构一致、行为一致、可分别独立运行」。

能力清单:
  - 日志 (文件 + 控制台)
  - 配置加载 / 原子保存 + 滚动备份
  - 凭证池: 多 Key 轮换, 支持 ENC[...] / env:XXX / 明文 / 空串(免密钥)
  - env.local.bat 兜底读取 (消除「没走 bat 就静默空 key」的坑)
  - 冷却注册表 (粒度: group::model::key_id)
  - 每 Key 统计与自动失效检测
  - HTTP POST/GET JSON (含错误码归一)
  - 单实例守护 (pid 文件 + 端口占用检查)

零第三方依赖: 纯标准库。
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
import hmac
import ipaddress

import crypto_dpapi

try:
    import activity as _activity_mod
except ImportError:      # 单独拷贝 gw_core 时不应崩溃
    _activity_mod = None

# ---------------------------------------------------------------- 本地代理绕过
# 网关经常需要调用本机其它服务 (如 127.0.0.1:8198 图片适配层、
# 127.0.0.1:8199 视频适配层、127.0.0.1:8797/8798/8799 健康检查)。
# 若环境里设置了 HTTP_PROXY/HTTPS_PROXY (本机常驻代理用于翻墙访问外部
# API), urllib 默认会把 127.0.0.1 的请求也发往代理, 导致本地调用挂死
# (表现为任务永远「进行中」)。这里强制把 localhost 加入 no_proxy,
# 既保证本地调用直连, 又不影响外部 API 继续走代理。
_LOCAL_NO_PROXY = "127.0.0.1,localhost,::1"


def _ensure_local_proxy_bypass():
    """仅把 localhost 加入 no_proxy (旧行为: 外部上游仍走代理)。"""
    for _key in ("NO_PROXY", "no_proxy"):
        _cur = os.environ.get(_key, "")
        _parts = [p.strip() for p in _cur.split(",") if p.strip()]
        _changed = False
        for _h in _LOCAL_NO_PROXY.split(","):
            if _h not in _parts:
                _parts.append(_h)
                _changed = True
        if _changed:
            os.environ[_key] = ",".join(_parts)


def _apply_outbound_proxy_policy():
    """
    出站代理策略 (提速关键):

    网关对外调用各 AI 上游 (agnes / 智谱 / pollinations / requesty / kilo /
    ovh / freetheai / unorouter / modelscope / intern-ai / aliyun ...)。
    本机若设置了 HTTP_PROXY/HTTPS_PROXY (常驻代理/VPN, 如 127.0.0.1:52738),
    标准库 urllib 默认会把【所有】出站请求也发往该代理。实测本机环境:
      - 全部上游直连均可达 (无需翻墙);
      - 直连比走代理快数倍 (例: 智谱 0.08s vs 0.76s; pollinations 0.66s vs 2.96s)。
    而网关的看门狗/控制面板常以带 HTTP_PROXY 的环境拉起子进程, 导致上游调用
    被强制绕道本地代理, 每个请求叠加 0.3~3s 延迟, 表现为「整体变慢」。

    因此默认一律直连: 设 NO_PROXY=* (覆盖全部主机, 大小写双写), urllib 即跳过代理。
    若确有上游在国内被墙、必须翻墙, 设环境变量 GW_OUTBOUND_PROXY=1 即可回到
    旧行为 (仅 localhost 绕过, 外部仍走代理)。
    """
    if os.environ.get("GW_OUTBOUND_PROXY", "").strip() == "1":
        _ensure_local_proxy_bypass()          # 旧行为: 仅 localhost 绕过
        return
    for _key in ("NO_PROXY", "no_proxy"):
        os.environ[_key] = "*"                # 默认: 出站一律直连


# 模块导入即生效: 任何网关只要 import gw_core, 出站即走直连 (除非显式开代理)。
_apply_outbound_proxy_policy()


# ---------------------------------------------------------------- 活动追踪绑定
# 各网关在启动时调用 bind_activity(ActivityLog(...))。
# 绑定后, 本文件里所有 HTTP 往返都会自动记成一条过程记录; 未绑定时是空操作。
_ACTIVITY = None


def bind_activity(act):
    global _ACTIVITY
    _ACTIVITY = act
    return act


def _trace(url, method, note=None, key=None):
    """当前线程有活动上下文时返回一个 Trace, 否则返回 None。"""
    if _ACTIVITY is None:
        return None
    try:
        return _activity_mod.trace_call(_ACTIVITY, url, method, note, key)
    except Exception:
        return None

# ---------------------------------------------------------------- 路径解析
def _resolve_base_dir():
    """定位运行时根目录 (兼容 PyInstaller 打包后的 exe)。"""
    here = os.path.dirname(os.path.abspath(__file__))
    cands = []
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        cands += [exe_dir, os.path.dirname(exe_dir), os.getcwd()]
    else:
        cands += [here, os.getcwd()]
    for c in cands:
        if c and os.path.exists(os.path.join(c, "image-config.json")):
            return c
    for c in cands:
        if c and os.path.exists(os.path.join(c, "video-config.json")):
            return c
    return cands[0] if cands else here


BASE_DIR = _resolve_base_dir()


def set_base_dir(p):
    """由网关脚本显式指定运行目录.

    gw_core 现在放在 gateways/shared/, 不能再用自身位置推断配置/输出目录,
    所以每个网关启动时调用一次: gw_core.set_base_dir(os.path.dirname(__file__))。
    """
    global BASE_DIR
    if p:
        BASE_DIR = os.path.abspath(p)
    return BASE_DIR


def path_of(*parts):
    return os.path.join(BASE_DIR, *parts)


# ---------------------------------------------------------------- 日志
# 日志里出现密钥的形态: URL query、Authorization 头、各家 key 前缀。
# 500 兜底现在会 LOG.exception 打全栈, 栈里可能带着请求 URL, 必须统一打码。
_SECRET_REDACT = [
    (re.compile(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s\"',;}]+"), r"\1***"),
    (re.compile(r"(?i)((?:[?&\s]|^)(?:key|api[_-]?key|token|access[_-]?token|sig|"
                r"signature|secret|password)=)[^\s\"',;}]+", re.M), r"\1***"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}"), "sk-***"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}"), "AIza***"),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"), "gh*_***"),
    (re.compile(r"\bhf_[A-Za-z0-9]{20,}"), "hf_***"),
    (re.compile(r"\bxox[baprs]-[A-Za-z0-9\-]{10,}"), "xox*-***"),
]


def redact(text):
    """把文本里的密钥/令牌替换成 ***。非字符串原样返回。"""
    if not isinstance(text, str) or not text:
        return text
    for pat, rep in _SECRET_REDACT:
        text = pat.sub(rep, text)
    return text


class RedactFormatter(logging.Formatter):
    """在格式化结果上打码, 不改 record 本身 —— 多 handler 共享同一条 record。"""

    def format(self, record):
        return redact(super().format(record))


def _env_int(key, default):
    try:
        v = int(os.environ.get(key, "") or default)
        return v if v > 0 else default
    except Exception:
        return default


def init_log(name, log_path=None):
    """
    初始化日志。文件日志不可用时降级为纯控制台 —— 日志写不进去也要能跑,
    不能因为一个文件句柄就把整个网关卡死在启动阶段。

    文件日志按大小轮转 (默认 10MB × 5 份, 可用 EG_LOG_MAX_BYTES /
    EG_LOG_BACKUPS 覆盖), 避免 gateway.log 无限增长; 落盘与控制台输出
    都经过 redact() 打码。
    """
    if not log_path:
        log_path = path_of("logs", f"{name}.log")
    try:
        os.makedirs(os.path.dirname(log_path), exist_ok=True)
    except Exception:
        pass

    logger = logging.getLogger(name)
    logger.setLevel(logging.INFO)
    logger.handlers.clear()
    logger.propagate = False

    fmt = RedactFormatter("%(asctime)s %(levelname)s %(message)s")

    max_bytes = _env_int("EG_LOG_MAX_BYTES", 10 * 1024 * 1024)
    backups = _env_int("EG_LOG_BACKUPS", 5)
    try:
        import logging.handlers as _lh
        fh = _lh.RotatingFileHandler(log_path, maxBytes=max_bytes,
                                     backupCount=backups, encoding="utf-8")
        fh.setFormatter(fmt)
        logger.addHandler(fh)
    except Exception as e:
        print(f"[warn] 日志文件不可用 ({log_path}): {e} —— 降级为控制台日志",
              file=sys.stderr)

    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    logger.addHandler(sh)
    return logger


# ---------------------------------------------------------------- 配置
def load_config(path):
    with open(path, "r", encoding="utf-8") as f:
        return json.load(f)


def _trim_backups(dirpath, prefix, max_backups):
    try:
        files = [f for f in os.listdir(dirpath)
                 if f.startswith(prefix) and f.endswith(".json")]
        files.sort(reverse=True)
        for f in files[max_backups:]:
            try:
                os.remove(os.path.join(dirpath, f))
            except Exception:
                pass
    except Exception:
        pass


def save_cfg_atomic(path, cfg, backup=True, max_backups=5):
    dirpath = os.path.dirname(path) or "."
    base = os.path.basename(path)
    if backup and os.path.exists(path):
        stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
        try:
            # P4 修复: 备份必须是「覆盖前的旧配置」, 否则回滚无效。
            # 此前误把即将写入的新 cfg 写进 .bak, 回滚时拿到的还是新值。
            with open(path, "r", encoding="utf-8") as old_f:
                old_cfg = old_f.read()
            with open(os.path.join(dirpath, f"{base}.bak-{stamp}"),
                      "w", encoding="utf-8") as f:
                f.write(old_cfg)
        except Exception:
            pass
        _trim_backups(dirpath, f"{base}.bak-", max_backups)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


# ---------------------------------------------------------------- 时间
def utc_day():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


# ---------------------------------------------------------------- 凭证解析
def _env_local_cands():
    """env.local.bat 候选路径.

    gw_core 本身就在 shared/ 里, 所以「同目录的 env.local.bat」就是三网关共用的那份。
    """
    here = os.path.dirname(os.path.abspath(__file__))
    return [
        path_of("env.local.bat"),              # 网关自己的目录 (可覆盖共用配置)
        os.path.join(here, "env.local.bat"),   # gateways/shared/env.local.bat
        os.path.join(os.getcwd(), "env.local.bat"),
    ]


def env_local_value(env_name):
    """直接从 env.local.bat 读取变量值 (环境变量未注入时的兜底)。"""
    for cand in _env_local_cands():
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


def build_credential_list(group, log=None):
    """
    构建某组的凭证池。

    Returns:
        [(key_id, key_value, fallback_to_next_model), ...]
        key_value 允许为空串 —— 表示免密钥通道。
    """
    creds = group.get("credentials")
    if not creds:
        # 向后兼容: 单 key 模式
        env = group.get("api_key_env", "")
        if env:
            v = os.environ.get(env) or env_local_value(env)
            if v:
                return [("legacy", v, False)]
        return []

    result = []
    for c in sorted(creds, key=lambda x: x.get("order", 0)):
        cid = c.get("id", f"k{len(result)}")
        raw = c.get("value", "")
        fallback = bool(c.get("fallback_to_next_model", False))

        key_val = crypto_dpapi.resolve_credential_value(raw)

        if key_val is None or (key_val == "" and raw.startswith("env:")):
            # 加密串解密失败 / 环境变量未注入 -> 逐级兜底
            env = group.get("api_key_env", "")
            if env:
                key_val = os.environ.get(env) or env_local_value(env)
            if not key_val and raw.startswith("env:"):
                key_val = env_local_value(raw[4:])

        if key_val is None:
            if log:
                log.warning("组 %s 凭证 %s 解析失败 (环境变量缺失或密文无效)",
                            group.get("name"), cid)
            continue

        result.append((cid, key_val, fallback))

    return result


def member_key(gname, model, key_id=None):
    """冷却键: 凭证池模式含 key_id, 单 key 模式保持原样。"""
    if key_id and key_id != "legacy":
        return f"{gname}::{model}::{key_id}"
    return f"{gname}::{model}"


def mask_key(k):
    """日志脱敏: 只留前 6 后 4。"""
    if not k:
        return "(empty/免密钥)"
    if len(k) <= 12:
        return k[:2] + "*" * (len(k) - 2)
    return f"{k[:6]}...{k[-4:]}"


# ---------------------------------------------------------------- 模型缩写
def parse_size_pixels(size_str):
    """解析尺寸字符串为 (宽, 高, 像素总数)。

    支持 '1024x1024' / '1280x720' 显式像素, 以及常见档位
    '720P'/'1080P'/'1K'/'2K'/'4K'/'512'/'1024'。
    用于图片/视频网关按「请求分辨率上限」筛选模型 (B 阶段限制维度硬筛)。
    解析失败返回 (0, 0, 0) (调用方据此视为「未知/不限制」)。
    """
    if not size_str:
        return (0, 0, 0)
    s = str(size_str).upper().strip()
    m = re.match(r"^(\d{2,5})\s*[X*]\s*(\d{2,5})$", s)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        return (w, h, w * h)
    table = {
        "720P": (1280, 720), "1080P": (1920, 1080), "1K": (1920, 1080),
        "2K": (2048, 1080), "1440P": (2560, 1440), "4K": (3840, 2160),
        "512": (512, 512), "1024": (1024, 1024),
    }
    if s in table:
        w, h = table[s]
        return (w, h, w * h)
    return (0, 0, 0)


def derive_abbr(model):
    """
    从模型名推导一个文件名/标签安全的短缩写, 便于区分不同模型生成的产物
    (图片/视频文件名、活动标题都靠它一眼看出是哪个模型出的)。

    规则:
      - 小写化, 去掉末尾的 ":free" 标记后再拼回 "-f" 后缀
      - 首词(前 5 字符) + 版本号(纯数字 token, 如 2.5/3.8) + 末词(前 4 字符)
      - 仅保留 [a-z0-9_-], 总长度封顶 16
    用户可在成员配置里用 abbr 字段手动覆盖。

    例: "cogview-3-flash" -> "cogvi-3-flash", "tunix-pony:free" -> "tunix-pony-f"
        "DeepSeek-V4.1-Flash" -> "deeps-1-flas", "agnes-image-2.5-flash" -> "agnes-2.5-flas"
        "flux.1-schnell:free" -> "flux-1-schn-f"
    """
    if not model:
        return "na"
    s = str(model).lower()
    free = s.endswith(":free")
    if free:
        s = s[:-5]
    toks = [t for t in re.split(r"[^a-z0-9]+", s) if t]
    if not toks:
        return "na"
    nums = ".".join(t for t in toks if t.isdigit())
    first = toks[0][:5]
    if len(toks) == 1:
        abbr = first
    else:
        last = toks[-1][:4]
        abbr = first
        if nums:
            abbr += "-" + nums
        if last != first:
            abbr += "-" + last
    if free:
        abbr += "-f"
    abbr = re.sub(r"[^a-z0-9\-_]", "", abbr)
    return abbr[:16] or "na"


def sanitize_abbr(abbr):
    """把用户手填的缩写清洗成文件名安全字符串 (空则返回空串, 交由 derive_abbr 兜底)。"""
    if not abbr:
        return ""
    a = re.sub(r"[^a-zA-Z0-9\-_]", "", str(abbr)).strip("-_")
    return a[:16]


def model_abbr(member):
    """取成员的有效缩写: 优先用成员自带的 abbr 字段, 否则由模型名推导。"""
    m = member or {}
    ab = sanitize_abbr(m.get("abbr"))
    if ab:
        return ab
    return derive_abbr(m.get("model"))


# ---------------------------------------------------------------- 冷却注册表
class Cooldown:
    """key -> 冷却到期时间 (monotonic) + 原因。"""

    def __init__(self):
        self.lock = threading.Lock()
        self.until = {}
        self.reason = {}

    def set(self, key, seconds, why):
        with self.lock:
            self.until[key] = time.monotonic() + seconds
            self.reason[key] = why

    def clear(self, key):
        with self.lock:
            self.until.pop(key, None)
            self.reason.pop(key, None)

    def available(self, key):
        with self.lock:
            t = self.until.get(key)
            if t is None:
                return True
            return time.monotonic() >= t

    def remaining(self, key):
        with self.lock:
            t = self.until.get(key)
            if t is None:
                return 0
            return max(0.0, t - time.monotonic())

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


# ---------------------------------------------------------------- 统计
class KeyStats:
    """每个 key 的调用统计, 持久化到 json。"""

    def __init__(self, path):
        self.path = path
        self.lock = threading.Lock()
        self.stats = {}
        self._load()

    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                self.stats = json.load(f)
        except Exception:
            self.stats = {}

    def _save(self):
        try:
            with open(self.path, "w", encoding="utf-8") as f:
                json.dump(self.stats, f, ensure_ascii=False, indent=2)
        except Exception:
            pass

    def record(self, mk, event):
        with self.lock:
            s = self.stats.setdefault(mk, {
                "total": 0, "success": 0, "rate_limited": 0,
                "auth_error": 0, "server_error": 0, "network_error": 0,
                "queue_full": 0, "model_not_found": 0,
                "last_error": "", "last_ts": 0,
            })
            s["total"] += 1
            key = {
                "ok": "success",
                "rate_limited": "rate_limited",
                "auth_error": "auth_error",
                "server_error": "server_error",
                "network_error": "network_error",
                "queue_full": "queue_full",
                "model_not_found": "model_not_found",
            }.get(event)
            if key:
                s[key] += 1
            if event != "ok":
                s["last_error"] = event
            s["last_ts"] = int(time.time())
            self._save()
            return dict(s)


# ---------------------------------------------------------------- HTTP 工具
def _headers_to_dict(resp):
    try:
        return {k.lower(): v for k, v in resp.headers.items()}
    except Exception:
        return {}


def is_transient_network(exc_text):
    """
    网络层抖动特征: SSL 握手超时 / 连接被重置 / 读超时 / 临时解析失败。

    实测教训: 用 Python urllib 请求 Agnes、Pollinations 这类域名时,
    「_ssl.c:1015: The handshake operation timed out」是**间歇性假阳性**,
    同一请求换 curl 或稍后重试往往就正常。因此这类错误必须重试后再判定,
    绝不能据此把一个健康的上游判死。
    """
    return bool(re.search(
        r"handshake operation timed out|connection reset|connection aborted"
        r"|timed out|temporary failure|name resolution|ConnectionRefused",
        exc_text or "", re.I))


def _http_post_json_raw(url, headers, payload, timeout=120, retries=2,
                        retry_delay_sec=3):
    """
    POST JSON. 返回 (status, body_text, resp_headers)。status=0 表示网络层异常。

    HTTP 状态码错误 (4xx/5xx) 语义明确, 不重试; 只有网络层异常才重试 ——
    重试一个 400 请求毫无意义, 重试一次握手超时却常常直接成功。
    """
    data = json.dumps(payload).encode("utf-8")
    last = ""
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, data=data, method="POST")
        h = dict(headers or {})
        h.setdefault("Content-Type", "application/json")
        for k, v in h.items():
            if v is None:
                continue
            req.add_header(k, v)
        try:
            # 强制绕过系统代理
            proxy_handler = urllib.request.ProxyHandler({})
            opener = urllib.request.build_opener(proxy_handler)
            with opener.open(req, timeout=timeout) as r:
                body = r.read().decode("utf-8", errors="replace")
                return r.status, body, _headers_to_dict(r)
        except urllib.error.HTTPError as e:
            try:
                body = e.read().decode("utf-8", errors="replace")
            except Exception:
                body = ""
            return e.code, body, _headers_to_dict(e)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            if attempt < retries and is_transient_network(last):
                time.sleep(retry_delay_sec)
                continue
            return 0, last, {}
    return 0, last, {}


def _http_get_json_raw(url, headers, timeout=60):
    req = urllib.request.Request(url, method="GET")
    for k, v in (headers or {}).items():
        if v is None:
            continue
        req.add_header(k, v)
    try:
        # 强制绕过系统代理
        proxy_handler = urllib.request.ProxyHandler({})
        opener = urllib.request.build_opener(proxy_handler)
        with opener.open(req, timeout=timeout) as r:
            body = r.read().decode("utf-8", errors="replace")
            return r.status, body, _headers_to_dict(r)
    except urllib.error.HTTPError as e:
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            body = ""
        return e.code, body, _headers_to_dict(e)
    except Exception as e:
        return 0, f"{type(e).__name__}: {e}", {}


def _http_get_binary_raw(url, headers, timeout=120, retries=2, retry_delay_sec=3):
    """
    GET 直取二进制 (图片/视频字节流)。

    用于 Pollinations 这类「零注册零 Key、GET 直接返回图片二进制」的上游 ——
    它们不提供 OpenAI 风格的 JSON 接口, 只能拿到裸字节。网关负责落盘后
    再包装成 OpenAI 兼容的 JSON 响应。

    返回 (status, bytes, resp_headers)。status=0 表示网络层异常。
    网络层异常同 http_post_json 一样会自动重试。
    """
    h = dict(headers or {})
    h.setdefault("User-Agent", "media-gateway/1.0")
    last = ""
    for attempt in range(retries + 1):
        req = urllib.request.Request(url, method="GET")
        for k, v in h.items():
            if v is None:
                continue
            req.add_header(k, v)
        try:
            # 强制绕过系统代理
            proxy_handler = urllib.request.ProxyHandler({})
            opener = urllib.request.build_opener(proxy_handler)
            with opener.open(req, timeout=timeout) as r:
                return r.status, r.read(), _headers_to_dict(r)
        except urllib.error.HTTPError as e:
            try:
                body = e.read()
            except Exception:
                body = b""
            return e.code, body, _headers_to_dict(e)
        except Exception as e:
            last = f"{type(e).__name__}: {e}"
            if attempt < retries and is_transient_network(last):
                time.sleep(retry_delay_sec)
                continue
            return 0, last.encode("utf-8"), {}
    return 0, last.encode("utf-8"), {}


# ---------------------------------------------------------------- 带追踪的包装
# 原始实现重命名为 _xxx_raw, 这里套一层自动记录过程, 原逻辑一行没改。
def http_post_json(url, headers, payload, timeout=120, retries=2,
                   retry_delay_sec=3, mk=None):
    _t = _trace(url, "POST", key=mk)
    status, body, hdrs = _http_post_json_raw(
        url, headers, payload, timeout, retries, retry_delay_sec)
    if _t is not None:
        _t.done(status, body)
    return status, body, hdrs


def http_get_json(url, headers, timeout=60, mk=None):
    _t = _trace(url, "GET", key=mk)
    status, body, hdrs = _http_get_json_raw(url, headers, timeout)
    if _t is not None:
        _t.done(status, body)
    return status, body, hdrs


def http_get_binary(url, headers, timeout=120, retries=2, retry_delay_sec=3, mk=None):
    _t = _trace(url, "GET", key=mk)
    status, data, hdrs = _http_get_binary_raw(
        url, headers, timeout, retries, retry_delay_sec)
    if _t is not None:
        _t.done(status, b"<binary %d bytes>" % (len(data) if data else 0))
    return status, data, hdrs


_RA_UNIT_SEC = {
    "s": 1, "sec": 1, "secs": 1, "second": 1, "seconds": 1,
    "m": 60, "min": 60, "mins": 60, "minute": 60, "minutes": 60,
    "h": 3600, "hr": 3600, "hrs": 3600, "hour": 3600, "hours": 3600,
}


def _ra_seconds(num, unit):
    """把 "30 min" / "1800s" 这类写法折成秒, 并夹在 [1, 86400] 内。"""
    try:
        val = float(num) * _RA_UNIT_SEC.get((unit or "s").lower(), 1)
    except (TypeError, ValueError):
        return None
    return max(1, min(int(round(val)), 86400))


# 上游 Retry-After 的硬上限(秒)。免费池会给出异常值: ovhcloud 曾回 2214574s(约 25 天),
# 原样采用等于让这个 key 静默死掉一个月, 日志里也看不出是上游乱给。
# 默认按 24h 封顶(与 body 文案解析原本的 86400 上限一致), 可用 EG_RETRY_AFTER_MAX 覆盖。
RETRY_AFTER_MAX_SEC = int((os.environ.get("EG_RETRY_AFTER_MAX") or "86400").strip() or 86400)


def get_retry_after(headers, default_sec, body=None):
    """取建议重试等待秒数, 并统一封顶 RETRY_AFTER_MAX_SEC。

    解析规则见 _get_retry_after_impl。封顶只在这一层做, 三个网关 (llm/image/video)
    拿到的是同一个有界值; 组级饱和与回给客户端的等待时长在各自调用点再收窄。
    """
    try:
        sec = int(_get_retry_after_impl(headers, default_sec, body))
    except Exception:
        return default_sec
    if sec <= 0:
        return 1
    return min(sec, max(1, RETRY_AFTER_MAX_SEC))


def _get_retry_after_impl(headers, default_sec, body=None):
    """
    取建议重试等待秒数。优先级:
      1. Retry-After 响应头 (大小写不敏感)
      2. 响应体里的英文文案: "retry in 1800s" / "retry after 42s" /
         "try again in 30 seconds" / "retry in 30 min"
      3. 响应体里的间隔式文案: "1 request every 30 min per account" (UnoRouter 免费池)
      4. 响应体里的中文文案: "请 30 秒后重试" / "每 30 分钟调用一次"
    """
    try:
        # HTTP 头大小写不敏感: 显式兼容各种写法
        v = None
        for k, val in (headers or {}).items():
            if str(k).lower() == "retry-after":
                v = val
                break
        if v:
            return max(1, int(float(v)))
    except Exception:
        pass
    if body:
        txt = str(body)
        unit_re = r"(seconds?|secs?|s|minutes?|mins?|m|hours?|hrs?|h)\b"
        # 英文: retry in 1800s / retry after 42s / try again in 30 seconds / retry in 30 min
        m = re.search(r"(?:retry|try\s+again)\s*(?:after|in)\s*(\d+(?:\.\d+)?)\s*" + unit_re,
                      txt, re.I)
        if not m:
            # 间隔式: every 30 min (UnoRouter: "1 request(s) every 30 min per account")
            m = re.search(r"every\s*(\d+(?:\.\d+)?)\s*" + unit_re, txt, re.I)
            if m:
                sec = _ra_seconds(m.group(1), m.group(2))
                if sec:
                    return sec
        else:
            sec = _ra_seconds(m.group(1), m.group(2))
            if sec:
                return sec
        # 向后兼容: 只有 "retry after 42" 没写单位时按秒处理
        m = re.search(r"(?:retry\s*after|retry\s*in|try\s*again\s*in)\s*(\d+)\b", txt, re.I)
        if m:
            return max(1, min(int(m.group(1)), 86400))
        # 中文: "请 30 秒后重试" / "60秒后再调用" / "每 10 秒调用一次"
        m = re.search(r"(\d+)\s*秒(?:钟)?\s*(?:后|再|之?内)?\s*(?:重试|再试|调用|请求)", txt)
        if not m:
            m = re.search(r"每\s*(\d+)\s*秒(?:钟)?\s*(?:调用|请求|重试)", txt)
        if not m:
            # 中文分钟/小时: "每 30 分钟一次"
            m = re.search(r"每\s*(\d+)\s*分钟\s*(?:调用|请求|重试|一次)?", txt)
            if m:
                return max(1, min(int(m.group(1)) * 60, 86400))
        if not m:
            # 通用: "wait 15" / "throttled for 20" (数值后紧跟秒单位词)
            m = re.search(r"(?:wait|throttl\w*|cool\w*)\D{0,12}(\d+)\s*(?:s|秒)", txt, re.I)
        if m:
            return max(1, int(m.group(1)))
    return default_sec


# ---------------------------------------------------------------- 错误分类
def is_rate_limited(status, body):
    if status == 429:
        return True
    # Pollinations 免 Key 档: 402 + "Free limit reached" (每 IP 每 45s 1 张图),
    # 本质是限流而不是「要付费」, 按限流冷却即可自动恢复。
    if status == 402 and re.search(r"free.?limit|limit reached", body or "", re.I):
        return True
    return bool(re.search(r"rate.?limit|quota|too many requests", body or "", re.I))


def is_quota_error(status, body):
    """
    账户余额/配额耗尽 (如 Agnes 的 insufficient_user_quota -> 403,
    百炼的 Arrearage -> 400)。

    与 auth_error 的关键区别: 这是「钱不够」而不是「key 无效」——
    同一个 key 仍然可以用来调用免费模型, 所以冷却时长应更短,
    且只冷却当前 member (冷却键本身含 model 名, 天然是模型级)。
    """
    return bool(re.search(
        r"insufficient_user_quota|insufficient_quota|quota.?exceeded"
        r"|out of quota|arrearage|balance.?insufficient|payment.?required",
        body or "", re.I))


def is_auth_error(status, body):
    if status in (401, 403):
        return True
    return bool(re.search(r"invalid api key|unauthorized|authentication|permission denied",
                          body or "", re.I))


def is_server_error(status):
    return 500 <= status < 600


def is_queue_full(status, body):
    """视频生成常见: 上游推理队列打满。"""
    if status == 503:
        return True
    return bool(re.search(r"queue.?full|capacity|overload|busy", body or "", re.I))


def is_model_not_found(status, body):
    if status == 404:
        return True
    return bool(re.search(r"model.?not.?found|does not exist|unknown model|invalid model",
                          body or "", re.I))


# ---------------------------------------------------------------- 取值工具
def dig_path(obj, path):
    """
    按 'a.b[0].c' 形式从嵌套 dict/list 里取值, 取不到返回 None。

    用于把各上游五花八门的结果字段 (智谱的 video_result[0].url、
    Agnes 的 video_url) 统一交给配置描述, 而不是在代码里 if/else 分叉。
    """
    if not path:
        return None
    cur = obj
    for part in str(path).split("."):
        m = re.match(r"^([^\[\]]*)((?:\[\d+\])*)$", part)
        if not m:
            return None
        key, idxs = m.group(1), m.group(2)
        if key:
            if isinstance(cur, dict):
                cur = cur.get(key)
            else:
                return None
        for i in re.findall(r"\[(\d+)\]", idxs):
            if isinstance(cur, list) and len(cur) > int(i):
                cur = cur[int(i)]
            else:
                return None
    return cur


def apply_request_overrides(fwd, member):
    """
    成员级参数覆写 —— 把各家契约差异留在配置里, 不写死进代码。

    支持三种指令:
      drop  : 删除键 (如智谱视频不需要 Agnes 的 mode / seconds)
      rename: 改键名
      set   : 设置键; 值可为常量, 或
              {"source": 来源键, "default": 兜底值, "values": {原值: 新值}}
              用于把 "720P" 映射成 "1280x720" 这类转换

    执行顺序刻意是「先算 set 的值 -> drop -> rename -> 落 set」:
    映射的来源键可能正是待删除的临时键 (如 _size_pixel),
    先删就取不到值了。
    """
    ov = member.get("request_overrides") or {}

    # 1) 基于原始 fwd 计算 set 的目标值
    computed = {}
    for k, spec in (ov.get("set") or {}).items():
        if isinstance(spec, dict) and ("source" in spec or "values" in spec):
            val = fwd.get(spec.get("source", k), spec.get("default"))
            vmap = spec.get("values")
            if vmap:
                val = vmap.get(str(val), spec.get("default", val))
            computed[k] = val
        else:
            computed[k] = spec

    # 2) 删除
    for k in (ov.get("drop") or []):
        fwd.pop(k, None)

    # 3) 改名
    for old, new in (ov.get("rename") or {}).items():
        if old in fwd:
            fwd[new] = fwd.pop(old)

    # 4) 落值
    for k, v in computed.items():
        if v is not None:
            fwd[k] = v

    # 5) 清掉内部临时字段
    # 约定: 下划线前缀的键 (如 _size_pixel) 只在网关内部用来做参数换算,
    # 绝不能出现在发给上游的请求体里 —— 否则上游会报
    # "xxx is not an allowed request field".
    for k in [k for k in fwd if str(k).startswith("_")]:
        fwd.pop(k, None)

    return fwd


# ---------------------------------------------------------------- 单实例守护
def write_pid(path):
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
    except Exception:
        pass


def enforce_single_instance(host, port, log=None):
    """
    单实例守护: 端口能 bind 就说明没有其它实例, 放行启动。

    刻意不再去 kill 占用端口的进程 —— 那样既容易误杀无关进程, 也依赖
    netstat/taskkill 子进程 (在受限/沙箱环境下会卡住甚至被拦截)。
    端口真被占用时直接报错退出, 由用户决定怎么办。
    """
    import socket

    # 1) 先尝试独占 bind。刻意不设 SO_REUSEADDR —— 在 Windows 上设了它,
    #    多个进程可以同时绑同一个端口, 单实例守护就形同虚设。
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind((host, port))
        s.close()
        return True
    except OSError:
        s.close()

    # 2) bind 失败: 区分「真有实例在服务」和「只是 TIME_WAIT 残留」,
    #    后者应放行, 否则重启网关会被自己上一轮的残留挡住。
    try:
        c = socket.create_connection((host, port), timeout=2)
        c.close()
        if log:
            log.error("端口 %s:%s 已有实例在服务, 启动中止", host, port)
        return False
    except OSError:
        if log:
            log.warning("端口 %s:%s 仅残留 TIME_WAIT, 放行启动", host, port)
        return True


# ---------------------------------------------------------------- 文件下载
def download_to_file(url, dest, timeout=300, log=None):
    """下载 url 到 dest。返回 (ok, error_or_size)。

    2026-12-08: 改成"边下边写 .part, 完成后原子改名"。
    旧写法是把整个视频读进内存再一次写盘, 中途被杀会留下一个截断的 .mp4,
    调用方无法分辨它是不是完整成片; 现在磁盘上要么没有这个文件, 要么是完整的。
    """
    part = dest + ".part"
    try:
        os.makedirs(os.path.dirname(dest), exist_ok=True)
        req = urllib.request.Request(url, method="GET")
        req.add_header("User-Agent", "media-gateway/1.0")
        # 强制绕过系统代理
        proxy_handler = urllib.request.ProxyHandler({})
        opener = urllib.request.build_opener(proxy_handler)
        size = 0
        with opener.open(req, timeout=timeout) as r, open(part, "wb") as f:
            while True:
                chunk = r.read(1024 * 1024)
                if not chunk:
                    break
                f.write(chunk)
                size += len(chunk)
        os.replace(part, dest)
        return True, size
    except Exception as e:
        try:
            if os.path.exists(part):
                os.remove(part)
        except Exception:
            pass
        return False, f"{type(e).__name__}: {e}"


# ---------------------------------------------------------------- 入站安全
# 设计取舍 (与 dsh-our-free-model 一致):
#   - 核心只绑环回 (127.* / ::1), 跨机访问由独立 LAN 中继承接;
#   - 中继用与本地 key 完全不同的 lan_key, 是唯一面向网络的组件;
#   - 本模块只提供「纯函数工具」, 不主动改任何网关行为。缺 security 配置时
#     全部回退到安全默认值 (鉴权关、绑定仅环回/私网), 即零行为改变。

def _safe_equal(a, b):
    """常量时间比较, 防时序攻击。任一为 None 直接 False。"""
    if a is None or b is None:
        return False
    a = a if isinstance(a, bytes) else str(a).encode("utf-8")
    b = b if isinstance(b, bytes) else str(b).encode("utf-8")
    return hmac.compare_digest(a, b)


def is_loopback_host(host):
    """host 是否为环回地址 (127.* / ::1 / localhost)。"""
    if not host:
        return False
    h = str(host).strip().lower()
    if h in ("localhost", "127.0.0.1", "::1", "0:0:0:0:0:0:0:1"):
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return h == "localhost"


def validate_bind_host(host):
    """
    校验监听绑定地址。安全原则 (钉死现状后定):
      - 拒绝 0.0.0.0 / :: / *  (通配暴露, 除非显式中继+鉴权, 本函数一律拒)
      - 拒绝公网 IP / 裸域名   (DNS 重绑定风险, 且不应直绑公网)
      - 放行 127.* / ::1 / 私网段(10/8,172.16/12,192.168/16) / 链路本地 169.254/16
      - localhost 放行 (解析由系统负责, 但 dsh 经验: 生产应校验解析结果全环回)

    Returns:
        (ok: bool, reason: str)
    """
    if not host:
        return False, "绑定地址为空"
    h = str(host).strip().lower()
    if h in ("0.0.0.0", "::", "*", ""):
        return False, "拒绝绑定通配地址 %r (请改用显式私网 IP 或环回 127.0.0.1)" % host
    if h == "localhost":
        return True, "localhost"
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # 裸域名: 有 DNS 重绑定风险, 一律拒 (fail closed)
        return False, "拒绝绑定主机名 %r (DNS 重绑定风险, 请改用 IP)" % host
    if ip.is_unspecified:
        return False, "拒绝绑定未指定地址 %r" % host
    if ip.is_loopback:
        return True, "环回地址"
    if ip.is_private or ip.is_link_local:
        return True, "私网/链路本地地址"
    # 公网 IP: 网关不应直绑公网, 跨机请走 LAN 中继
    return False, "拒绝绑定公网地址 %r (跨机访问请启用 LAN 中继)" % host


def resolve_security_keys(specs):
    """
    把 security 里的 keys / lan_key / client_keys 解析成明文值列表。
    复用 crypto_dpapi.resolve_credential_value, 支持 'env:XXX' / 'ENC[...]' / 明文。
    空串/None 跳过; 解析失败 (环境变量缺失/密文无效) 跳过并在返回中剔除。
    """
    out = []
    for spec in (specs or []):
        if not spec:
            continue
        val = crypto_dpapi.resolve_credential_value(spec)
        if val:
            out.append(val)
    return out


def _extract_inbound_key(headers):
    """从请求头取 inbound key: 优先 Authorization: Bearer, 其次 x-api-key。"""
    auth = (headers.get("Authorization") or "") if headers else ""
    if auth:
        a = auth.strip()
        if a.lower().startswith("bearer "):
            return a[7:].strip() or None
        if a.lower().startswith("bearer:"):
            return a[7:].strip() or None
        return a or None
    xk = (headers.get("x-api-key") or "") if headers else ""
    xk = xk.strip()
    return xk or None


def _send_401(handler, msg):
    """用标准 BaseHTTPRequestHandler API 回 401 (不依赖各网关的 _send 帮助方法)。"""
    try:
        body = json.dumps({"error": {"message": msg}}).encode("utf-8")
        handler.send_response(401)
        handler.send_header("Content-Type", "application/json; charset=utf-8")
        handler.send_header("WWW-Authenticate", "Bearer")
        handler.send_header("Content-Length", str(len(body)))
        handler.end_headers()
        handler.wfile.write(body)
    except Exception:
        pass


def check_inbound_auth(handler, security=None):
    """
    入站鉴权闸门。返回 True=放行, False=已拒 (已发 401)。

    逻辑:
      - security 缺失 / inbound_auth.enabled=false -> 直接放行 (本地零影响, 零回归)
      - exempt_paths (默认 /healthz) -> 放行 (给健康检查脚本用)
      - 否则必须携带合法 key (Authorization: Bearer 或 x-api-key), 常量时间比对
      - 启用但无可用 key -> fail closed (401, 防误锁则记日志)

    handler 需提供: .headers (HTTPMessage), .path (str), .send_response/.send_header/
    .end_headers/.wfile (标准 BaseHTTPRequestHandler 接口, 三网关均满足)。
    """
    sec = security or {}
    ia = sec.get("inbound_auth") or {}
    if not ia.get("enabled"):
        return True
    path = (handler.path or "/").split("?", 1)[0].rstrip("/") or "/"
    exempt = ia.get("exempt_paths") or ["/healthz"]
    for p in exempt:
        pe = str(p).rstrip("/") or "/"
        if path == pe or path.startswith(pe + "/"):
            return True
    keys = resolve_security_keys(ia.get("keys") or [])
    if not keys:
        _send_401(handler, "inbound auth enabled but no usable keys configured")
        return False
    provided = _extract_inbound_key(handler.headers)
    if provided and any(_safe_equal(provided, k) for k in keys):
        return True
    _send_401(handler, "missing or invalid inbound key")
    return False


def prepare_neg_for_member(d, g=None, m=None):
    """智能处理 negative_prompt: 支持其的源透传; 不支持的源拼入正向 prompt.

    避免上游 (如 agnes image/video text queue) 收到 negative_prompt 直接 400 拒单.
    - 成员/组显式标注 supports_negative_prompt=false -> 把 negative 拼到 prompt 尾部 ("; xxx")
    - 未标注或标 true -> 透传 negative_prompt (保持下游自定义行为)
    - 无 negative_prompt -> no-op
    """
    neg = d.pop("negative_prompt", None)
    if not neg:
        return d
    supports_neg = (
        (m and m.get("supports_negative_prompt") is not None and m.get("supports_negative_prompt"))
        or (g and g.get("supports_negative_prompt") is not None and g.get("supports_negative_prompt"))
    )
    if supports_neg:
        d["negative_prompt"] = neg
        return d
    existing = str(d.get("prompt", "")).strip()
    merged = (existing + "; " + str(neg)).strip()
    d["prompt"] = merged
    return d


# ---------------------------------------------------------------- 轮询调度 (方案1)
# 背景: 旧的 "内容 hash % N" 轮询, 相同 system prompt → 相同 hash → 每次固定打
# 同一个组/key, 触发上游限流。这里提供线程安全的全局递增计数器作为替代。
# 默认关闭 (strict 保持旧行为), 仅当 enhanced-config.json 的
# rotation.mode = "counter" 时启用。开关读一次缓存, 改配置需重启生效 (可接受)。
_ROT_LOCK = threading.Lock()
_ROT_COUNTERS = {}       # salt -> int
_ROT_MODE_CACHE = {}     # 缓存配置读取结果, 避免每请求读盘


def rotation_mode():
    """读取 rotation.mode: 'counter'(递增轮询) / 'hash'(旧行为, 默认)。"""
    if "mode" in _ROT_MODE_CACHE:
        return _ROT_MODE_CACHE["mode"]
    mode = "hash"
    try:
        # 优先从 core.config 读 (共享配置)
        _root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        if _root not in sys.path:
            sys.path.insert(0, _root)
        import core as _core
        mode = (_core.cfg().section("rotation", {}).get("mode") or "hash")
    except Exception:
        try:
            with open(os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                   "config", "enhanced-config.json"), "r", encoding="utf-8") as f:
                mode = (json.load(f).get("rotation") or {}).get("mode") or "hash"
        except Exception:
            pass
    _ROT_MODE_CACHE["mode"] = mode
    return mode


def rotation_offset(n, salt=""):
    """返回本次请求在 n 个候选上的轮转偏移 (0..n-1)。

    mode=hash (默认): 沿用旧的内容 hash 行为 —— 调用方自行算, 本函数返回 None,
      表示"请保持原逻辑"。这样默认零副作用。
    mode=counter: 线程安全全局递增, 每个 salt 独立计数, offset = counter % n。
    """
    if n <= 0:
        return 0
    if rotation_mode() != "counter":
        return None  # 调用方保留旧 hash 逻辑
    key = str(salt or "default")
    with _ROT_LOCK:
        c = _ROT_COUNTERS.get(key, 0)
        _ROT_COUNTERS[key] = c + 1
    return c % n
