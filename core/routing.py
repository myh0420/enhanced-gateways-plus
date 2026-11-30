# -*- coding: utf-8 -*-
"""
core/routing.py -- 路由变更审计 (Observer + 请求作用域 ContextVar)

背景
----
网关在下列情况会「静默」把请求交给另一个模型, 客户端只看响应体里的 model
字段才能察觉, 而 Anthropic / Gemini / Ollama 等适配响应甚至会把这个信息抹掉:

  1. 显式指定的模型被 ``enabled=false`` 停用 (成员级或组级);
  2. 指定的模型不在配置里 / 已被巡检标记为失效;
  3. 指定模型可用, 但调用失败后走了 fallback 链, 由别的模型完成;
  4. 未指定模型时, 配置的 default_model 已停用, 网关退化到其它候选。

本模块把「请求想要谁 / 实际用了谁 / 为什么换」收敛成一处判断, 并统一输出:

  响应头 (所有协议、所有状态都有)::

      X-Enhanced-Route: rerouted                 # auto | as-requested | default | rerouted | unavailable | fusion
      X-Enhanced-Route-Changed: true            # 仅改路由时出现, 即「已改路由」
      X-Enhanced-Route-Status: REROUTED         # 仅改路由时出现 (纯 ASCII, 便于网关/日志采集)
      X-Enhanced-Route-Requested-Model: <原模型>
      X-Enhanced-Route-Resolved-Model: <实际模型>
      X-Enhanced-Route-Reason: model_disabled   # 原因码

  响应体字段 (仅改路由 / 指定模型不可用时注入, 不污染正常 OpenAI 响应)::

      "enhanced_route": {
          "changed": true,
          "label": "已改路由",
          "requested_model": "...", "resolved_model": "...",
          "reason": "model_disabled", "reason_label": "指定模型已停用",
          "group": "...", "disabled_reason": "...", "disabled_at": "...",
          "specified": true, "served_by": "<group::model::key>"
      }

  事件总线: ``route.changed`` / ``route.unavailable`` (控制面板「日志事件」可见)。

设计
----
* ``inspect()`` 是纯函数, 依据配置里的组/成员 (复用 core.availability, 与
  ``/v1/models``、``/status``、``build_candidates`` 同源) 判定请求模型是否可用。
* ``attach()/report_via()/detach()`` 用 ``contextvars.ContextVar`` 把决策对象
  绑定到当前请求协程/线程: 业务内核只需在拿到 ``member_key`` 后上报一次,
  不必给 invoke 加参数; Fusion 的线程池不继承该上下文, 因此不会误标。
* ``evaluate()/headers_for()/body_field()`` 是纯函数, 流式 SSE、视频异步任务
  这些「不走请求管道」的路径也能直接复用。

纯 Python 标准库。
"""
from __future__ import annotations

import contextvars
from urllib.parse import quote

from . import availability as A
from .config import cfg
from .events import BUS

# 请求作用域: 一个 HTTP 请求对应一个 decision; 线程池里的 Fusion 子任务不继承
_CURRENT = contextvars.ContextVar("eg_route_decision", default=None)

_AUTO_NAMES = frozenset(("", "auto", "none", "default", "(auto)"))

REASON_LABELS = {
    "ok": "按请求路由",
    "auto": "网关自动选路",
    "fusion": "多模型融合",
    "default": "使用默认模型",
    "default_fallback": "默认模型不可用，已自动切换",
    "model_disabled": "指定模型已停用",
    "group_disabled": "指定模型所属组已停用",
    "unknown_model": "指定模型不存在或已被移除",
    "dead_model": "指定模型已被标记为失效",
    "upstream_fallback": "指定模型调用失败，已自动切换",
    "requested_unavailable": "指定模型不可用，已自动切换",
}

LABEL_CHANGED = "已改路由"
LABEL_UNAVAILABLE = "指定模型不可用"


def _norm(v):
    return str(v).strip() if v is not None else ""


def _safe_header(v):
    """HTTP 头值必须能 latin-1 编码; 非 ASCII 模型名退化为百分号转义。"""
    s = str(v)
    try:
        s.encode("latin-1")
        return s.replace("\r", "").replace("\n", "")
    except UnicodeEncodeError:
        return quote(s, safe="/:.-_@")


# ---------------------------------------------------------------- 判定

def _lookup(model, groups):
    """在配置里查模型, 返回 (available, info)。同名模型可能在多个组里出现。"""
    info = {"known": False, "reason": "unknown_model", "group": None,
            "disabled_reason": None, "disabled_at": None}
    first_disabled = None
    for g in groups or []:
        if not isinstance(g, dict):
            continue
        for m in g.get("members", []) or []:
            if not isinstance(m, dict) or _norm(m.get("model")) != model:
                continue
            info["known"] = True
            if A.is_disabled(g):
                reason = "group_disabled"
            elif A.is_disabled(m):
                reason = "model_disabled"
            else:
                return True, {
                    "known": True, "reason": "ok", "group": g.get("name"),
                    "disabled_reason": None, "disabled_at": None,
                }
            if first_disabled is None:
                first_disabled = {
                    "known": True, "reason": reason, "group": g.get("name"),
                    "disabled_reason": (m.get("disabled_reason")
                                        or g.get("disabled_reason")),
                    "disabled_at": (m.get("disabled_at") or g.get("disabled_at")),
                }
    return False, (first_disabled or info)


def inspect(requested, groups, default_model=None, dead_models=None):
    """生成请求作用域的路由决策对象 (可直接 JSON 序列化)。"""
    req = _norm(requested)
    low = req.lower()
    d = {
        "requested": req,
        "explicit": False,
        "default_model": False,
        "known": False,
        "available": False,
        "reason": "auto",
        "group": None,
        "disabled_reason": None,
        "disabled_at": None,
        "resolved": None,
        "served_by": None,
    }
    if low.startswith("fusion"):
        d["reason"] = "fusion"
        return d
    if low in _AUTO_NAMES:
        dm = _norm(default_model)
        if dm:
            d["requested"] = dm
            d["default_model"] = True
            ok, info = _lookup(dm, groups)
            d["known"] = info.get("known", False)
            d["available"] = ok
            d["group"] = info.get("group")
            d["disabled_reason"] = info.get("disabled_reason")
            d["disabled_at"] = info.get("disabled_at")
            if not ok:
                d["reason"] = ("default_fallback"
                               if info.get("reason") != "unknown_model"
                               else "default_fallback")
            else:
                d["reason"] = "default"
        return d

    d["explicit"] = True
    ok, info = _lookup(req, groups)
    d["known"] = info.get("known", False)
    d["available"] = ok
    d["reason"] = info.get("reason", "ok") if not ok else "ok"
    d["group"] = info.get("group")
    d["disabled_reason"] = info.get("disabled_reason")
    d["disabled_at"] = info.get("disabled_at")
    if ok and dead_models and req in dead_models:
        d["available"] = False
        d["reason"] = "dead_model"
    return d


def evaluate(decision, resolved=None, status=200, served_by=None):
    """把「决策 + 实际服务模型」归一成对外结果。纯函数, 可供非管道路径复用。"""
    d = decision or {}
    req_raw = _norm(d.get("requested"))
    res = _norm(resolved)
    explicit = bool(d.get("explicit"))
    default_mode = bool(d.get("default_model"))
    # "auto" / "fusion" 是虚拟模型, 客户端并没有指定具体模型, 谈不上「改路由」。
    # 只有显式指定、或网关默认模型被替换时才参与 changed 判定。
    req = "" if (not explicit and not default_mode) else req_raw
    unavailable = (not d.get("available")) and d.get("reason") not in (
        "auto", "ok", "fusion", "default")

    # fusion 是虚拟模型, body.model 会原样写回 "fusion", 不算实际模型
    if res.lower().startswith("fusion") and (req.lower().startswith("fusion") or not req):
        res = ""
    if res and res == req and unavailable:
        res = ""  # 请求模型已停用, 不可能由它自己完成, 视为未知实际模型

    changed = False
    # 202 (视频异步任务已受理) 同样代表「换了个模型成功完成」
    if 200 <= int(status or 0) < 300 and req:
        if res and res != req:
            changed = True
        elif unavailable and not res:
            # 请求模型明确不可用但仍返回 200: 必然由其它模型完成
            changed = True

    if changed:
        state = "rerouted"
    elif not (200 <= int(status or 0) < 300) and unavailable:
        state = "unavailable"
    elif d.get("reason") == "fusion":
        state = "fusion"
    elif explicit:
        state = "as-requested"
    elif default_mode:
        state = "default"
    else:
        state = "auto"

    if changed:
        reason = d.get("reason") if unavailable else "upstream_fallback"
        if reason in ("auto", "ok", "fusion", "default"):
            reason = "requested_unavailable"
    elif unavailable:
        reason = d.get("reason", "unknown_model")
    elif state == "fusion":
        reason = "fusion"
    elif state == "default":
        reason = "default"
    elif state == "auto":
        reason = "auto"
    else:
        reason = "ok"

    return {
        "changed": changed,
        "state": state,
        "label": (LABEL_CHANGED if changed else
                  LABEL_UNAVAILABLE if state == "unavailable" else
                  REASON_LABELS.get(reason, reason)),
        "requested_model": req or None,
        "resolved_model": res or None,
        "reason": reason,
        "reason_label": REASON_LABELS.get(reason, reason),
        "group": d.get("group"),
        "disabled_reason": d.get("disabled_reason"),
        "disabled_at": d.get("disabled_at"),
        "specified": explicit,
        "served_by": _norm(served_by or d.get("served_by")) or None,
    }


def headers_for(result):
    """生成统一响应头。头值一律 latin-1 安全。"""
    r = result or {}
    h = {"X-Enhanced-Route": str(r.get("state", "auto"))}
    if r.get("changed"):
        h["X-Enhanced-Route-Changed"] = "true"
        h["X-Enhanced-Route-Status"] = "REROUTED"
    if r.get("requested_model"):
        h["X-Enhanced-Route-Requested-Model"] = _safe_header(r["requested_model"])
    if r.get("resolved_model"):
        h["X-Enhanced-Route-Resolved-Model"] = _safe_header(r["resolved_model"])
    if r.get("reason") and r["reason"] != "ok":
        h["X-Enhanced-Route-Reason"] = _safe_header(r["reason"])
    return h


def body_field(result):
    """仅「已改路由」/「指定模型不可用」时返回要注入到响应体的字段内容。"""
    r = result or {}
    if r.get("changed"):
        return dict(r, label=LABEL_CHANGED)
    if r.get("state") == "unavailable":
        return dict(r, label=LABEL_UNAVAILABLE)
    return None


# ---------------------------------------------------------------- 请求作用域

def attach(ctx, groups, default_model=None, dead_models=None):
    """管道 before 阶段: 建立当前请求的路由决策上下文。"""
    if not cfg().route_audit_enabled():
        ctx.meta["route"] = None
        return None
    d = inspect(ctx.model, groups, default_model=default_model,
                dead_models=dead_models)
    ctx.meta["route"] = d
    ctx.meta["route_token"] = _CURRENT.set(d)
    return d


def report_via(via, model_hint=None):
    """业务内核上报实际服务者。

    ``via`` 通常是 ``member_key()`` 的产物 ``group::model::key_id``,
    也接受纯模型 ID。不在请求作用域内时静默忽略 (流式 / 后台任务安全)。
    """
    d = _CURRENT.get()
    if d is None:
        return
    raw = _norm(via)
    if not raw:
        return
    parts = raw.split("::")
    model = _norm(parts[1]) if len(parts) >= 2 else raw
    if not model:
        model = _norm(model_hint)
    d["served_by"] = raw
    if model:
        d["resolved"] = model


def detach(ctx):
    """管道 after 阶段: 取回决策并清理 ContextVar。"""
    tok = ctx.meta.get("route_token")
    if tok is not None:
        try:
            _CURRENT.reset(tok)
        except Exception:
            pass
    return ctx.meta.get("route")


def stream_headers(decision, resolved=None, status=200, served_by=None):
    """流式 / 非管道路径的一次性便捷入口: 决策 -> 响应头。"""
    if decision is None:
        return {}
    r = evaluate(decision, resolved=resolved, status=status, served_by=served_by)
    if r.get("changed"):
        BUS.publish("route.changed", component="stream",
                    requested=r.get("requested_model"),
                    resolved=r.get("resolved_model"), reason=r.get("reason"))
    return headers_for(r)


def recent(limit=20):
    """最近改路由事件, 供 /admin/enhanced 与管理端排查。"""
    return BUS.history(limit=limit, event="route.changed")
