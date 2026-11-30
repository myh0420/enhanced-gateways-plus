# -*- coding: utf-8 -*-
"""shared/need_estimate.py -- P16: 按调用方内容预估合理的输出需求(need), 用于选模型/预筛。

背景
----
调用方常按"最坏情况"写 max_tokens(如一律 8192), 而真实内容其实只需要几千 token。
大 need 会让 P14 能力路由/P6 硬筛去找"装得下 8192"的模型, 把本来 4096 就够的请求
推到大模型(慢/贵/易排队 429)。本模块按调用方实际内容预估一个合理的 need,
**只用于选模型/预筛, 不改发给上游的 max_tokens**(避免把用户真要的内容砍短)。

原则: 宁大勿小, 只向下收敛
------------------------
- 永远 <= 用户给的值(绝不超);
- 只在"用户值明显偏大"(> 预估 × 1.5)时才收敛, 否则原样返回(小请求零副作用);
- 收敛结果有 4096 下限, 防止估太小导致截断。

纯标准库, 无副作用, 不读写文件。
"""
from __future__ import annotations

import re

# ---- 默认护栏 (可被网关配置覆盖) ----
FLOOR = 4096          # 收敛后的 need 下限: 再大也不至于把 8192 砍到 4096 以下
CONVERGE_RATIO = 1.5  # 用户值 > 预估 × 该比 才动手收敛
SAFE_RATIO = 1.2      # 收敛时再乘该冗余, 宁大勿小
DEFAULT_PER_ELEM = 256  # 没给出单元素长度时, 每个元素默认预算的 token 数

_COUNT_PATTERNS = (
    r"长度\s*(\d+)",
    r"共\s*(\d+)\s*[集条项个章]",
    r"(\d+)\s*集",
    r"(\d+)\s*条",
    r"(\d+)\s*项",
    r"(\d+)\s*[个]?\s*episodes?",
    r"episode\s*[sS]*\D{0,3}(\d+)",
    r"数组.{0,6}?(\d+)\s*(?:个|项|条|元素|长度)",
)
_PER_ITEM_PATTERNS = (
    # 每集/每项/每个 至少/不少于/最少/至少X字(或 汉字/字符)
    r"每[集项条个章节]\D{0,8}?(?:至少|不少于|最少|最少要?)\D{0,3}?(\d{1,5})\s*(?:字|个汉字|汉字|字符|字左右|字左右?)",
    r"每[集项条个章节].{0,10}?(\d{1,5})\s*字",
    r"至少\s*(\d{1,5})\s*字",
)
_STRUCTURED_MARKERS = ("json", "数组", "schema", "严格", "每个字段", "对象")


def _user_text(payload):
    """把 payload 里调用方能说的话拼成一段文本(用于抽信号)。"""
    parts = []
    for m in (payload or {}).get("messages", []) or []:
        c = m.get("content")
        if isinstance(c, str):
            parts.append(c)
        elif isinstance(c, list):
            for p in c:
                if isinstance(p, dict) and isinstance(p.get("text"), str):
                    parts.append(p["text"])
    return " ".join(parts)


def _est_input_tokens(payload):
    """粗略输入 token(复用网关口径: cjk*1.0 + 非cjk*0.25, 无 tokenizer 依赖)。"""
    s = _user_text(payload)
    cjk = sum(1 for ch in s if "\u4e00" <= ch <= "\u9fff")
    non = len(s) - cjk
    return int(cjk * 1.0 + non * 0.25) + 1


def _explicit_count(text):
    m = text.lower()
    for pat in _COUNT_PATTERNS:
        r = re.search(pat, m)
        if r:
            try:
                return int(r.group(1))
            except (ValueError, IndexError):
                continue
    return None


def _per_item_chars(text):
    m = text.lower()
    for pat in _PER_ITEM_PATTERNS:
        r = re.search(pat, m)
        if r:
            try:
                return int(r.group(1))
            except (ValueError, IndexError):
                continue
    return None


def content_estimate(payload, floor=FLOOR, default_per_elem=DEFAULT_PER_ELEM):
    """仅凭调用方内容估"实际需要多少输出 token"(保守偏高)。无信号时返回 floor。"""
    text = _user_text(payload)
    est = floor
    n = _explicit_count(text)
    per = _per_item_chars(text)  # cjk 字, 约等于 token 数
    if n:
        per_tokens = per if per else default_per_elem
        est = max(est, int(n * per_tokens * 1.5))
    low = text.lower()
    if any(k in low for k in _STRUCTURED_MARKERS):
        est = max(est, int(floor * 1.2))
    est = max(est, int(_est_input_tokens(payload) * 0.3))  # 输入越长可能要越多输出
    return est


def estimate_need(payload, user_max_tokens, enabled=True,
                 floor=FLOOR, converge_ratio=CONVERGE_RATIO, safe_ratio=SAFE_RATIO):
    """按调用方内容预估合理 need(只用于选模型/预筛)。

    Returns:
        int: 收敛后的 need。保证:
          * 总是 <= user_max_tokens (绝不超用户值);
          * 用户值本来就合理(<= 预估×converge_ratio)时原样返回 -> 零副作用;
          * 收敛时结果 >= floor (宁大勿小, 防截断)。
        enabled=False 或用户没给 max_tokens 时, 原样返回 user_max_tokens。
    """
    try:
        user = int(user_max_tokens or 0)
    except (TypeError, ValueError):
        user = 0
    if not enabled or user <= 0:
        return user
    est = content_estimate(payload, floor=floor)
    # 用户值不算偏大 -> 不动, 保证小请求逐字不变。
    if user <= int(est * converge_ratio):
        return user
    # 收敛: new = min(user, max(est×safe_ratio, floor)); 且永不超 user、永不低于 floor(除非 user 本身 < floor)
    new = max(floor, int(est * safe_ratio))
    new = min(new, user)
    if user < floor:
        return user  # 用户本来就给了小值, 不放大
    return new


def cfg_enabled(cfg):
    """读配置开关; 缺省/未配置 = 开(用户定"默认开")。"""
    if not isinstance(cfg, dict):
        return True
    need = cfg.get("need_estimate") or {}
    if not isinstance(need, dict):
        return True
    # 显式 False 才关; 其它(缺省/true)都开
    return bool(need.get("enabled", True))
