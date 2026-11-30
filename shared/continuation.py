# -*- coding: utf-8 -*-
"""shared/continuation.py -- P15 长输出续写拼接（网关侧通用，不碰业务 JSON 结构）。

背景
----
P14 的能力路由解决了「池子里有装得下的模型就一次出」的问题。但真遇到
所有已知模型 out_max 都小于需求（死局），或者调用方明确要一次性拿回超长
结构化输出时，网关应该自己分段生成、合并后一次返回，而不是把半截 JSON
丢给调用方让它猜。

契约（调用方只需声明"我要长输出"，不必知道网关有哪些模型）
--------------------------------------------------------
请求头:
  X-EG-Long-Output: 1         开启（0/false 显式关闭；缺省=关闭）
  X-EG-Long-Max-Rounds: N     最多几轮（默认 6，1~20）
  X-EG-Long-Max-Seconds: N    总时限秒（默认 600，30~3600）
  X-EG-Long-Safety: N         单轮预算留白 token（默认 128，0~4096）
  X-EG-Long-Cap: N            单轮预算硬上限 token（默认 32768）
  X-EG-Long-JSON-Hint: 0      关闭"JSON 断点续写"提示（默认开）
请求体等价字段（头优先）:
  "long_output": true | {"max_rounds": N, "max_seconds": N, ...}

流程:
  网关按候选池最大 out_max 定单轮预算 -> 每轮在预算内生成 ->
  finish_reason=length 就把已生成内容作为 assistant 消息喂回、追加续写指令 ->
  下一轮 -> 字符串拼接 -> 一次 200 返回，usage 累加，附加 X-EG-Long-Output 头。

纯标准库，无副作用，不读写任何文件。
"""
from __future__ import annotations

import copy

# ---- 默认值 / 边界 ----
DEFAULT_MAX_ROUNDS = 6
DEFAULT_MAX_SECONDS = 600
DEFAULT_SAFETY = 128
DEFAULT_CAP = 32768
DEFAULT_FLOOR = 512
UNKNOWN_FALLBACK = 2048  # 候选 out_max 全部未知时的保守单轮预算

TRUTHY = frozenset(("1", "true", "yes", "on"))
FALSEY = frozenset(("0", "false", "no", "off", ""))

CONTINUE_PROMPT = (
    "你上一条消息因为输出长度限制被截断在中间。"
    "请从上一条消息最后的断点处无缝接着输出剩余内容。"
    "严格禁止：重复已经输出过的任何文字、添加 Markdown 围栏或代码块、"
    "添加任何解释或道歉、提前闭合 JSON 或数组。"
    "只输出剩余的原始内容，从断点处的下一个字符开始。"
)
JSON_HINT = (
    "如果断点在 JSON 字符串中间，从该字符串被截断处接着写完整；"
    "如果断点在数组中，继续输出后续元素直到数组结束。"
)

USAGE_KEYS = ("prompt_tokens", "completion_tokens", "total_tokens")


def _lower_headers(headers):
    out = {}
    for k, v in (headers or {}).items():
        try:
            out[str(k).lower()] = v
        except Exception:
            pass
    return out


def _bounded_int(value, default, lo, hi):
    try:
        n = int(value)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(hi, n))


def parse(payload, headers=None):
    """解析长输出契约。

    Returns:
        None  = 未开启 / 显式关闭（调用方行为完全不变）
        dict  = {"enabled": True, "max_rounds", "max_seconds", "safety",
                 "cap", "json_hint"}
    """
    h = _lower_headers(headers)
    raw = h.get("x-eg-long-output")
    opts = {}
    if raw is None:
        body_opt = (payload or {}).get("long_output")
        if body_opt is None:
            return None
        if isinstance(body_opt, dict):
            raw = "1"
            opts = body_opt
        else:
            raw = str(body_opt).strip().lower()
    else:
        raw = str(raw).strip().lower()

    if raw in FALSEY:
        return None
    if raw not in TRUTHY:
        # 未知值一律当关闭，避免误触发多轮（安全默认）
        return None

    def _num(hkey, bkey, default, lo, hi):
        v = h.get(hkey)
        if v is None:
            v = opts.get(bkey, default)
        return _bounded_int(v, default, lo, hi)

    jh = h.get("x-eg-long-json-hint")
    if jh is None:
        jh = opts.get("json_hint", True)
    json_hint = str(jh).strip().lower() not in FALSEY

    return {
        "enabled": True,
        "max_rounds": _num("x-eg-long-max-rounds", "max_rounds",
                           DEFAULT_MAX_ROUNDS, 1, 20),
        "max_seconds": _num("x-eg-long-max-seconds", "max_seconds",
                            DEFAULT_MAX_SECONDS, 30, 3600),
        "safety": _num("x-eg-long-safety", "safety", DEFAULT_SAFETY, 0, 4096),
        "cap": _num("x-eg-long-cap", "cap", DEFAULT_CAP, 256, 262144),
        "json_hint": json_hint,
    }


def round_budget(candidates, need, cfg=None):
    """按候选池最大 out_max 计算单轮预算 token 数。

    单轮预算 = min(need, clamp(最大 out_max - safety, floor, cap))；
    全部候选 out_max 未知时用 UNKNOWN_FALLBACK 保守起步，让 P6 观测库
    在首轮学习后校准下一轮。
    """
    cfg = cfg or {}
    caps = []
    for m in candidates or []:
        try:
            c = int((m or {}).get("out_max", 0) or 0)
        except (TypeError, ValueError):
            c = 0
        if c > 0:
            caps.append(c)
    safety = int(cfg.get("safety", DEFAULT_SAFETY))
    cap = int(cfg.get("cap", DEFAULT_CAP))
    if caps:
        # floor 只兜底"模型 out_max 本身就很小"，不能覆盖调用方显式给的小 cap
        gap = max(caps) - safety
        usable = min(cap, max(min(DEFAULT_FLOOR, cap), gap))
    else:
        usable = min(cap, UNKNOWN_FALLBACK)
    try:
        need = int(need or 0)
    except (TypeError, ValueError):
        need = 0
    return max(1, min(need, usable)) if need > 0 else usable


def build_messages(base_messages, partials, cfg=None):
    """构造第 N 轮 messages：原始消息 + 已生成 assistant + 续写指令。"""
    msgs = copy.deepcopy(list(base_messages or []))
    if not partials:
        return msgs
    prompt = CONTINUE_PROMPT
    if (cfg or {}).get("json_hint", True):
        prompt = prompt + "\n" + JSON_HINT
    msgs.append({"role": "assistant", "content": "".join(partials)})
    msgs.append({"role": "user", "content": prompt})
    return msgs


def extract(body):
    """从 OpenAI 兼容响应里取 (content, finish_reason, usage)。

    兼容两种历史结构：choices[0].message.content 与 choices[0].content；
    content 为 list 时拼接其中的 text 部分。
    """
    content, finish, usage = "", "", {}
    if not isinstance(body, dict):
        return content, finish, usage
    choices = body.get("choices") or []
    if choices and isinstance(choices[0], dict):
        ch = choices[0]
        c = (ch.get("message") or {}).get("content")
        if c is None:
            c = ch.get("content")
        if isinstance(c, list):
            parts = []
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    parts.append(p["text"])
            c = "".join(parts)
        if isinstance(c, str):
            content = c
        finish = str(ch.get("finish_reason") or "")
    u = body.get("usage")
    if isinstance(u, dict):
        usage = dict(u)
    return content, finish, usage


def merge_usage(usages):
    """累加各轮 usage；token 字段求和，非 token 字段保留首轮值。"""
    out = {}
    for u in usages or []:
        if not isinstance(u, dict):
            continue
        for k, v in u.items():
            if k in USAGE_KEYS:
                try:
                    out[k] = int(out.get(k, 0) or 0) + int(v or 0)
                except (TypeError, ValueError):
                    pass
            elif k not in out:
                out[k] = v
    return out


def reasoning_tokens_of(body):
    """读取本轮推理 token 数（reasoning 模型可能把预算全花在思考上，content 为空）。"""
    if not isinstance(body, dict):
        return 0
    u = body.get("usage") or {}
    if not isinstance(u, dict):
        return 0
    d = u.get("completion_tokens_details") or {}
    if isinstance(d, dict):
        try:
            return int(d.get("reasoning_tokens", 0) or 0)
        except (TypeError, ValueError):
            pass
    return 0


def looks_like_restart(partial, chunk, window=80):
    """模型是否从头重写（而非从断点续写）。

    判据：chunk 开头是已生成全文的前缀 -> 模型又把 partial 开头输出了一遍。
    不能用 partial[:window] == chunk[:window] —— partial 逐轮累积变长后会失配。
    """
    if not partial or not chunk:
        return False
    b = chunk[:window].strip()
    if len(b) < 16:
        return False
    return str(partial).strip().startswith(b)


def should_continue(finish, content, rounds_done, cfg=None, deadline_ok=True):
    """是否还需下一轮。finish_reason=length 且本轮有内容才续写。"""
    cfg = cfg or {}
    if not content or not deadline_ok:
        return False
    if rounds_done >= int(cfg.get("max_rounds", DEFAULT_MAX_ROUNDS)):
        return False
    return str(finish or "").lower() == "length"


def make_body(template, content, usage, meta=None):
    """用最后一轮响应作模板，替换为合并后的 content/usage + 长输出元数据。"""
    out = copy.deepcopy(template) if isinstance(template, dict) else {}
    choices = out.get("choices") or []
    if choices and isinstance(choices[0], dict):
        ch = choices[0]
        msg = ch.get("message")
        if isinstance(msg, dict) and ("content" in msg or msg.get("role") == "assistant"):
            msg["content"] = content
        elif "content" in ch:
            ch["content"] = content
        else:
            ch["message"] = {"role": "assistant", "content": content}
        ch["finish_reason"] = "stop"
    if not choices:
        out["choices"] = [{"index": 0, "message": {"role": "assistant", "content": content},
                           "finish_reason": "stop"}]
    if usage:
        out["usage"] = usage
    out["_eg_long"] = dict(meta or {})
    return out


def meta_header(meta):
    """生成 X-EG-Long-Output 响应头值。"""
    if not isinstance(meta, dict):
        return None
    return "rounds=%d;tokens=%d;merged=1" % (
        int(meta.get("rounds", 0) or 0),
        int(meta.get("completion_tokens", 0) or 0))
