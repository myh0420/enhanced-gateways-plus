# -*- coding: utf-8 -*-
"""shared/capability_route.py -- 按输出需求自动选模型 (auto 意图别名).

背景
----
调用方不该知道网关里有哪些模型、各自输出上限。历史上调用方写死
``model=agnes-2.5-flash``，而它 out_max=4096；10 集大纲要 16192 token，
必然截断成半截 JSON（断在 beats，``episodes`` 排在末位永远轮不到）。

让调用方去查 /models、比对 out_max、自己挑一个装得下的——不现实：
网关手里本来就有全部模型 + 输出上限 + 可用性，选模型是网关的活。

两种入口
--------
1. auto 别名：payload.model 为 ``auto`` / ``auto:long`` / ``none`` / 空 等虚拟名
   -> 网关按 ``max_tokens`` 从候选池挑 out_max 够且可用的成员，排在最前。
2. 点名降级：payload.model 是具体模型，但它的 out_max < 需求的 max_tokens
   -> 不硬发（必然截断），自动降级到候选池里装得下的成员。

排序口径
--------
fit(out_max >= need) > unknown(未观测, 放行) > too_small(已知不够, 末尾)。
档内先按 priority(组/成员偏好分, 高者优先)稳定排序, 同优先级保持调用方给的
候选顺序（含 round-robin 打乱）, 保证同档内有轮询随机性、不会每次都撞同一个上游。
priority 只在档内生效: 装不下的成员不会因为优先级高就跳到 fit 前面（那是 P6
输出预算判定的职责）。死局（fit 和 unknown 都没有）时按 priority + 原顺序
best-effort，不误杀全部请求（与 P6 输出预算硬筛的死局兜底同口径）。

纯标准库，无副作用。
"""
from __future__ import annotations

# 虚拟别名：请求里带这些名字时不点名具体模型，由网关按能力选。
# auto:xxx 形式（如 auto:long）也一律视为 auto。
AUTO_NAMES = frozenset(("", "auto", "none", "default", "(auto)", "auto:long"))


def is_auto(model):
    """是否 auto 意图别名（auto 及 auto:后缀 都算）。"""
    s = str(model or "").strip().lower()
    return s in AUTO_NAMES or s.startswith("auto:")


def out_max_of(member):
    """安全读取候选成员的输出天花板；未知/异常返回 0。"""
    try:
        return int((member or {}).get("out_max", 0) or 0)
    except (TypeError, ValueError):
        return 0


def member_desc(member):
    """日志友好的成员描述 'group::model'。"""
    if not member:
        return None
    g = member.get("_group") or {}
    return "%s::%s" % (g.get("name") or "?", member.get("model") or "?")


def priority_of(member):
    """组/成员偏好分, 越大越优先; 缺省 0。

    取值顺序: 成员 _priority (build_candidates 从组成员/组级 priority 注入)
    -> 成员 priority -> 0。异常一律当 0, 不让一个写坏的字段影响路由。
    """
    m = member or {}
    v = m.get("_priority")
    if v is None:
        v = m.get("priority")
    try:
        return int(v or 0)
    except (TypeError, ValueError):
        return 0


def _prefer(seq):
    """同档内按优先级稳定重排: 高分在前, 同分保持传入顺序(即保留轮转随机性)。

    优先级只在 "档内" 生效 —— 装不下的成员不会因为优先级高就跳到 fit 前面,
    那是 P6 输出预算判定的职责, 两者不能互相覆盖。
    """
    return sorted(seq, key=lambda m: -priority_of(m))


def plan(candidates, model, need, hard=True):
    """生成能力路由计划（纯函数，不改传入候选的元素）。

    Args:
        candidates: build_candidates() 的结果（已含 out_max 注入、已 round-robin）。
        model:      请求里的 model 字段。
        need:       本次请求的输出需求（max_tokens）。
        hard:       是否启用硬降级；关时只做 auto 排序，点名不动（便于灰度）。

    Returns:
        dict:
          auto        是否 auto 别名模式
          downgraded  是否点名降级（点名模型装不下）
          requested   原样 model
          need        int 输出需求
          ranked      重排后的候选池（新列表）
          fit         装得下(或未知)的候选数
          selected    首选成员的 'group::model'（仅日志）
          deadlock    True = 所有成员 out_max 已知且都 < need，无人能承接
          reason      决策原因码: as_requested | auto_capability |
                      output_budget_downgrade | no_budget | disabled
    """
    req = str(model or "").strip()
    auto = is_auto(req)
    cands = list(candidates or [])
    try:
        need = int(need or 0)
    except (TypeError, ValueError):
        need = 0

    base = {
        "auto": auto, "downgraded": False, "requested": req,
        "need": need, "ranked": cands, "fit": len(cands),
        "selected": member_desc(cands[0]) if cands else None,
        "selected_priority": priority_of(cands[0]) if cands else 0,
        "deadlock": False,
        "reason": "no_budget",
    }
    # 没写 max_tokens：没有输出预算信号，auto 也无从筛选。
    # 但组偏好仍然生效（否则"让某个组当首选"在短请求上会静默失效）：
    # 无 priority 的候选全部是 0 分，稳定排序后顺序逐字不变 —— 零副作用。
    if need <= 0:
        if auto:
            ranked = _prefer(cands)
            base.update({"ranked": ranked,
                         "selected": member_desc(ranked[0]) if ranked else None,
                         "selected_priority": priority_of(ranked[0]) if ranked else 0})
        return base

    # 点名模式：先看点名模型装不装得下。
    downgraded = False
    if not auto:
        exact = next((m for m in cands if m.get("model") == req), None)
        exact_max = out_max_of(exact)
        if hard and exact and exact_max and need > exact_max:
            downgraded = True

    # 正常点名且装得下：完全不动候选池，行为逐字不变（零副作用）。
    if not auto and not downgraded:
        base["reason"] = "as_requested"
        return base

    # auto 或点名降级：按 out_max 适配度重排。
    fit, unknown, small = [], [], []
    for m in cands:
        cap = out_max_of(m)
        if cap == 0:
            unknown.append(m)       # 未知：放行，P6 观测库会后续校准
        elif cap >= need:
            fit.append(m)           # 已知装得下：首选
        else:
            small.append(m)         # 已知不够：垫底
    ranked = _prefer(fit) + _prefer(unknown) + _prefer(small)
    # 死局：所有成员 out_max 已知且都 < need，无人能一次承接。
    # 保持原顺序 best-effort，同时置 deadlock=True 让网关明确报错，
    # 不再静默截断成半截 JSON 骗调用方解析失败（续写拼接由上层另做）。
    deadlock = not fit and not unknown
    if deadlock:
        ranked = _prefer(cands)

    base.update({
        "downgraded": downgraded,
        "ranked": ranked,
        "fit": len(fit) + len(unknown),
        "selected": member_desc(ranked[0]) if ranked else None,
        "selected_priority": priority_of(ranked[0]) if ranked else 0,
        "deadlock": deadlock,
        "reason": "auto_capability" if auto else "output_budget_downgrade",
    })
    return base
