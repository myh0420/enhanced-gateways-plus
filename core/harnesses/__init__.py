# -*- coding: utf-8 -*-
"""
core/harnesses -- 客户端(Harness)适配层 (Registry + Adapter)

位于 protocols.py 之上: protocols 管「请求体是什么格式」, harnesses 管
「这是哪个客户端、怎么让它连到本网关、它支持什么能力」。

对外 API:
  registry()                     返回只读的名称 -> 适配器映射
  detect(headers, payload, path) 按请求特征推断客户端, 失败返回 None
  apply(harness, base_url, token) 注入环境变量并返回快照
  restore(snapshot)              还原环境变量
  describe_all()                 给控制面板用的清单

纯新增目录, 未接入任何网关主流程, 不调用即零副作用。
"""
from .base import HarnessAdapter, HarnessCapabilities, header
from .claude_code import HARNESS as CLAUDE_CODE
from .cline import HARNESS as CLINE
from .codex import HARNESS as CODEX

# 注册顺序 = detect 优先级。codex 会把 /responses 路径认领, 故排最后。
_REGISTRY = {
    CLAUDE_CODE.name: CLAUDE_CODE,
    CLINE.name: CLINE,
    CODEX.name: CODEX,
}


def registry():
    """返回 {name: adapter} 的副本 (调用方改它不影响注册表)。"""
    return dict(_REGISTRY)


def get(name):
    return _REGISTRY.get(name)


def detect(headers=None, payload=None, path=None):
    """按注册顺序匹配; 都不匹配返回 None (交给默认 openai 处理)。"""
    for adapter in _REGISTRY.values():
        try:
            if adapter.detect(headers=headers, payload=payload, path=path):
                return adapter
        except Exception:
            continue
    return None


def apply(harness, base_url, token, **extra):
    """harness 可传名称字符串或适配器实例。返回 env 快照供 restore()。"""
    obj = get(harness) if isinstance(harness, str) else harness
    if not isinstance(obj, HarnessAdapter):
        raise ValueError("unknown harness: %r" % (harness,))
    return obj.apply(base_url, token, **extra)


def restore(snapshot):
    HarnessAdapter.restore(snapshot)


def describe_all():
    return {name: adapter.describe() for name, adapter in _REGISTRY.items()}


__all__ = [
    "HarnessAdapter", "HarnessCapabilities", "header",
    "registry", "get", "detect", "apply", "restore", "describe_all",
    "CLAUDE_CODE", "CLINE", "CODEX",
]
