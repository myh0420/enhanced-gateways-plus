# -*- coding: utf-8 -*-
"""
core -- Enhanced Gateways 统一分层骨架

分层:
  config     统一配置 / 端口解析 (Singleton + Repository)
  router     端点注册表 (Registry)
  middleware 请求管道 (Chain of Responsibility + Strategy + Template Method)
  protocols  多协议适配 (Adapter)
  cache      响应缓存 (Decorator + Repository)
  fusion     多模型融合 (Strategy + Mediator)
  events     事件总线 (Observer)
  repo       状态原子读写 (Repository)
  availability 停用标识唯一判断入口 (组/成员 enabled, 保证路由/列表/状态一致)
  routing    路由变更审计 (请求模型 -> 实际模型, 输出「已改路由」响应头/字段)
  health     增强健康/自检端点

四个组件 (llm / image / video / control-panel) 共用这一层,
业务内核仍留在各自目录, 消除重复胶水代码。纯 Python 标准库。
"""
from .config import Config, cfg, resolve_port
from .router import Router
from .repo import JsonRepo, apply_port_to_cfg
from .events import BUS, EventBus
from .cache import ResponseCache, get_cache
from . import protocols, fusion, middleware, routing
from .availability import (
    is_disabled, is_enabled, active_groups, active_members,
    iter_active, callable_model_ids, derive_capabilities,
)

__all__ = [
    "Config", "cfg", "resolve_port",
    "Router", "JsonRepo", "apply_port_to_cfg",
    "BUS", "EventBus", "ResponseCache", "get_cache",
    "protocols", "fusion", "middleware", "routing",
    "is_disabled", "is_enabled", "active_groups", "active_members",
    "iter_active", "callable_model_ids", "derive_capabilities",
    "health_payload", "bootstrap_port",
]

__version__ = "1.2.0"


def bootstrap_port(component, cfg_dict=None):
    """
    组件启动时的标准入口: 解析端口并写回组件配置字典。
    用法:  port = bootstrap_port("llm", CFG)
    返回 port (int)。

    P3: 顺带触发一次性配置类型校验 (config_validation.enabled 默认 false,
    零副作用)。校验逻辑异常一律吞掉, 绝不影响网关启动; 只有显式
    config_validation.strict=true 且类型确实错误时才阻断。
    """
    try:
        from .config import validate_startup
        validate_startup(component)
    except Exception:
        # 默认告警模式不应阻断; strict 模式由 validate_startup 自己抛 ValueError,
        # 这里一律不吞——严格模式需要让启动失败暴露给用户。
        cv = {}
        try:
            from .config import Config
            cv = Config.get().section("config_validation")
        except Exception:
            pass
        if cv.get("strict", False):
            raise
    p = resolve_port(component)
    if cfg_dict is not None:
        apply_port_to_cfg(cfg_dict, component, p)
    return p


def health_payload(component, router=None, extra=None):
    """增强版 /healthz 统一输出: 端口 + 能力开关 + 缓存统计 + 事件计数 + 路由表。"""
    c = Config.get()
    out = {
        "ok": True,
        "service": "enhanced-" + component,
        "enhanced": True,
        "core_version": __version__,
        "port": c.resolve_port(component),
        "ports": c.resolve_all_ports(),
        "protocols": {k: c.protocol_enabled(k)
                      for k in ("anthropic", "gemini", "ollama")},
        "cache": get_cache(component).stats(),
        "fusion": {"enabled": c.fusion_enabled(),
                   "size": c.fusion_cfg().get("size", 3),
                   "names": c.fusion_cfg().get("names", ["fusion"])},
        "events": BUS.counters(),
        "route_audit": c.route_audit_cfg(),
        "route_changed_recent": routing.recent(5),
    }
    if router is not None:
        out["routes"] = router.table()
    if isinstance(extra, dict):
        out.update(extra)
    return out
