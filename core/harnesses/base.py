# -*- coding: utf-8 -*-
"""
core/harnesses/base.py -- Harness 适配器基类 (Adapter + Registry)

一层位于「协议适配」之上的抽象: protocols.py 负责请求体格式互转,
harnesses 负责「某个具体客户端怎么连进来」——注入哪些环境变量、
保留哪些原生能力、如何通过请求特征识别客户端。

借鉴 self-contained 的设计要点 (不复制任何第三方代码):
  * 用环境变量强制客户端走本网关, 避免客户端 settings 文件里残留的
    旧 BASE_URL / TOKEN 把请求偷偷发到别处 (managed 标记)。
  * 每个 harness 显式声明能力 (stream / tool_use / interleaved_thinking),
    上层可据此决定是否降级。

纯标准库。apply() 记录原值, restore() 可还原, 便于测试与零副作用启停。
"""
import os
import threading

_LOCK = threading.RLock()


class HarnessCapabilities:
    """能力标记常量 (不是枚举, 便于 frozenset 直接比较)。"""
    STREAM = "stream"
    TOOL_USE = "tool_use"
    INTERLEAVED_THINKING = "interleaved_thinking"
    IMAGE_INPUT = "image_input"


def header(headers, name):
    """大小写不敏感地取 header 值; headers 非 dict 时返回空串。

    BaseHTTPRequestHandler.headers 是 http.client.HTTPMessage (email 结构),
    不是 dict —— 只判断 isinstance(dict) 会让线上识别永远拿到空 UA
    (2026-12-06 实测: 真实请求 harness 一直识别不出来)。这里优先用它的
    get() (大小写不敏感), 再退化到 items() 遍历。
    """
    if headers is None:
        return ""
    if isinstance(headers, dict):
        want = name.lower()
        for k, v in headers.items():
            if str(k).lower() == want:
                return str(v or "")
        return ""
    g = getattr(headers, "get", None)
    if callable(g):
        try:
            v = g(name)
            if v is not None:
                return str(v)
        except Exception:
            pass
    items = getattr(headers, "items", None)
    if callable(items):
        want = name.lower()
        try:
            for k, v in items():
                if str(k).lower() == want:
                    return str(v or "")
        except Exception:
            return ""
    return ""


class HarnessAdapter:
    """具体客户端适配器的基类。子类只需覆盖类属性与 detect()。"""

    name = "base"
    protocol = "openai"
    capabilities = frozenset()
    env_base_url_keys = ()       # 要注入的 BASE_URL 变量列表
    env_api_key_keys = ()        # 要注入的 TOKEN 变量列表
    managed_flags = {}           # 覆盖客户端 settings 残留值的开关

    def build_env(self, base_url, token, **extra):
        """只构造 env 字典, 不写 os.environ (纯函数, 便于测试)。"""
        out = {}
        for key in self.env_base_url_keys:
            out[key] = str(base_url)
        for key in self.env_api_key_keys:
            out[key] = str(token)
        out.update(self.managed_flags)
        for key, value in extra.items():
            out[key] = str(value)
        return out

    def apply(self, base_url, token, **extra):
        """
        写入 os.environ 并返回快照 (用于 restore)。
        快照含每个键的原值, 原本不存在记为 None。
        """
        env = self.build_env(base_url, token, **extra)
        snapshot = {}
        written = []
        with _LOCK:
            try:
                for key, value in env.items():
                    snapshot[key] = os.environ.get(key)
                    os.environ[key] = value
                    written.append(key)
            except Exception:
                # P4: 写到一半失败时回滚已写键, 避免环境处于"半注入"脏状态。
                for key in written:
                    old = snapshot.get(key)
                    if old is None:
                        os.environ.pop(key, None)
                    else:
                        os.environ[key] = old
                raise
        return snapshot

    @staticmethod
    def restore(snapshot):
        """按快照还原 os.environ; 原本不存在的键删除。"""
        if not isinstance(snapshot, dict):
            return
        with _LOCK:
            for key, old in snapshot.items():
                if old is None:
                    os.environ.pop(key, None)
                else:
                    os.environ[key] = old

    def detect(self, headers=None, payload=None, path=None):
        """识别请求是否来自本 harness。基类默认不识别, 子类覆盖。"""
        return False

    def describe(self):
        """给控制面板 / 日志用的自描述。"""
        return {
            "name": self.name,
            "protocol": self.protocol,
            "capabilities": sorted(self.capabilities),
            "env_keys": list(self.env_base_url_keys) + list(self.env_api_key_keys),
            "managed_flags": dict(self.managed_flags),
        }
