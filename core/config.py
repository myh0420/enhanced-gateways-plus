# -*- coding: utf-8 -*-
"""
core/config.py -- 统一配置中心 (Singleton + Repository)

职责:
  * 读取 Enhanced Gateways 根目录 config/enhanced-config.json
  * 端口可配置化: 环境变量 EG_<COMP>_PORT > 配置文件 ports.<comp> > defaults.<comp>
  * 为四个组件提供统一的配置访问入口, 消除各网关各自读 json 的重复逻辑

纯标准库。设计:
  - Singleton: 进程内只解析一次配置 (Config.get())
  - Repository: 配置/缓存等状态读写收敛到本模块与 core/repo.py
"""
import json
import os
import sys
import threading
from dataclasses import dataclass

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_CONFIG_PATH = os.path.join(_ROOT, "config", "enhanced-config.json")
_STATE_DIR = os.path.join(_ROOT, "enh_state")

# 组件默认端口 (当用户既没配环境变量、也没写配置文件时的最终兜底)
_FALLBACK_DEFAULTS = {"llm": 8797, "image": 8798, "video": 8799, "tts": 8796, "panel": 8897}
_ENV_KEYS = {
    "llm": "EG_LLM_PORT",
    "image": "EG_IMAGE_PORT",
    "video": "EG_VIDEO_PORT",
    "tts": "EG_TTS_PORT",
    "panel": "EG_PANEL_PORT",
}


class Config:
    """单例配置仓库。"""
    _instance = None
    _lock = threading.Lock()

    def __init__(self):
        self._data = {}
        self._mtime = 0
        self.reload()

    @classmethod
    def get(cls):
        if cls._instance is None:
            with cls._lock:
                if cls._instance is None:
                    cls._instance = Config()
        return cls._instance

    def reload(self):
        try:
            with open(_CONFIG_PATH, "r", encoding="utf-8") as f:
                self._data = json.load(f)
            self._mtime = os.path.getmtime(_CONFIG_PATH)
        except Exception:
            self._data = {}
        return self._data

    def raw(self):
        """返回配置字典 (调用方只读)。"""
        return self._data

    def section(self, name, default=None):
        v = self._data.get(name)
        return v if isinstance(v, dict) else (default or {})

    def state_dir(self):
        try:
            os.makedirs(_STATE_DIR, exist_ok=True)
        except Exception:
            pass
        return _STATE_DIR

    @staticmethod
    def root_dir():
        return _ROOT

    def resolve_port(self, component):
        """
        端口解析 (优先级从高到低):
          1. 环境变量 EG_<COMP>_PORT
          2. 配置文件 ports.<comp>
          3. 配置文件 defaults.<comp>
          4. 内置 _FALLBACK_DEFAULTS
        返回 int 端口。
        """
        env_key = _ENV_KEYS.get(component)
        if env_key:
            env_val = os.environ.get(env_key, "").strip()
            if env_val:
                try:
                    p = int(env_val)
                    if 1 <= p <= 65535:
                        return p
                except ValueError:
                    pass
        ports = self.section("ports")
        if component in ports:
            try:
                return int(ports[component])
            except (TypeError, ValueError):
                pass
        defaults = self.section("defaults")
        if component in defaults:
            try:
                return int(defaults[component])
            except (TypeError, ValueError):
                pass
        return _FALLBACK_DEFAULTS.get(component, 8797)

    def resolve_all_ports(self):
        return {c: self.resolve_port(c) for c in _FALLBACK_DEFAULTS}

    def cache_enabled(self, component):
        c = self.section("cache", {"enabled": False})
        if not c.get("enabled", False):
            return False
        comps = c.get("components")
        return component in comps if isinstance(comps, list) else True

    def cache_ttl(self):
        return int(self.section("cache").get("ttl_sec", 600))

    def cache_max(self):
        return int(self.section("cache").get("max_entries", 500))

    def fusion_enabled(self):
        return bool(self.section("fusion").get("enabled", False))

    def fusion_cfg(self):
        return self.section("fusion")

    def protocol_enabled(self, name):
        return bool(self.section("protocols").get(name, False))

    def route_audit_cfg(self):
        """路由变更审计配置 (缺省全开, 保持向后兼容)。"""
        out = {"enabled": True, "annotate_body": True, "emit_events": True}
        out.update(self.section("route_audit"))
        return out

    def route_audit_enabled(self):
        return bool(self.route_audit_cfg().get("enabled", True))

    def route_audit_body(self):
        return bool(self.route_audit_cfg().get("annotate_body", True))

    def route_audit_events(self):
        return bool(self.route_audit_cfg().get("emit_events", True))

    def token_compression_cfg(self):
        """Token 压缩配置; 缺省 enabled=false (默认关闭, 零副作用)。"""
        out = {"enabled": False, "drop_empty": True, "merge_system": True}
        out.update(self.section("token_compression"))
        return out

    def token_compression_enabled(self):
        return bool(self.token_compression_cfg().get("enabled", False))


# ---------------------------------------------------------------- 类型化配置视图
# 显式调用 typed() 时才校验; 不改变 Config.get() 的现有行为 (默认零副作用)。

@dataclass(frozen=True)
class Ports:
    llm: int = 8797
    image: int = 8798
    video: int = 8799
    tts: int = 8796
    panel: int = 8897


@dataclass(frozen=True)
class CacheCfg:
    enabled: bool = False
    ttl_sec: int = 600
    max_entries: int = 500
    components: tuple = ()


@dataclass(frozen=True)
class TokenCompressionCfg:
    enabled: bool = False
    drop_empty: bool = True
    merge_system: bool = True


_VALIDATION_DONE = {"v": False}


def typed(data=None):
    """
    把配置字典转成类型化 dataclass 视图, 类型错误时抛 ValueError。

    用法:  from core.config import typed; t = typed(cfg().raw())
    接入启动: validate_startup() 在 bootstrap_port() 里被四个网关调用,
              默认 config_validation.enabled=false 时跳过, 零副作用。
    """
    d = data if isinstance(data, dict) else Config.get().raw()

    def as_int(v, default, label):
        if v is None:
            return default
        try:
            return int(v)
        except (TypeError, ValueError):
            raise ValueError("配置项 %s 应为整数, 实际为 %r" % (label, v))

    def as_bool(v, default, label):
        if v is None:
            return default
        if isinstance(v, bool):
            return v
        raise ValueError("配置项 %s 应为布尔值, 实际为 %r" % (label, v))

    ports_raw = d.get("ports") or {}
    cache_raw = d.get("cache") or {}
    tc_raw = d.get("token_compression") or {}
    ports = Ports(**{
        k: as_int(ports_raw.get(k), getattr(Ports, k), "ports.%s" % k)
        for k in Ports.__dataclass_fields__
    })
    comps = cache_raw.get("components")
    cache = CacheCfg(
        enabled=as_bool(cache_raw.get("enabled"), False, "cache.enabled"),
        ttl_sec=as_int(cache_raw.get("ttl_sec"), 600, "cache.ttl_sec"),
        max_entries=as_int(cache_raw.get("max_entries"), 500, "cache.max_entries"),
        components=tuple(comps) if isinstance(comps, list) else (),
    )
    tc = TokenCompressionCfg(
        enabled=as_bool(tc_raw.get("enabled"), False, "token_compression.enabled"),
        drop_empty=as_bool(tc_raw.get("drop_empty"), True, "token_compression.drop_empty"),
        merge_system=as_bool(tc_raw.get("merge_system"), True, "token_compression.merge_system"),
    )
    return {"ports": ports, "cache": cache, "token_compression": tc}


def validate_startup(component=None, strict=None):
    """
    启动时的类型校验钩子 (由 core.bootstrap_port 调用, 四处网关共用)。

    行为由 config/enhanced-config.json 的 config_validation 段控制:
      - enabled=false (默认, 零副作用): 连 typed() 都不调用, 直接返回 None。
      - enabled=true, strict=false: 类型错误仅打印告警到 stderr, 不阻断启动。
      - enabled=true, strict=true : 类型错误抛 ValueError, 阻断启动。
      - strict 参数显式传入时覆盖配置里的 strict。

    进程内只执行一次 (避免四网关/多次 bootstrap_port 重复告警)。
    返回 typed() 的结果字典, 或 None(跳过/校验失败告警模式)。
    """
    cv = Config.get().section("config_validation")
    if not bool(cv.get("enabled", False)):
        return None
    if _VALIDATION_DONE["v"]:
        return None
    _VALIDATION_DONE["v"] = True
    is_strict = bool(cv.get("strict", False)) if strict is None else bool(strict)
    try:
        return typed(Config.get().raw())
    except ValueError as e:
        msg = "[config-validate] 类型校验失败(%s): %s" % (component or "config", e)
        if is_strict:
            raise ValueError(msg)
        print(msg + "  [strict=false, 仅告警, 启动继续]", file=sys.stderr)
        return None


def reset_validation_state():
    """仅测试用: 清除一次性校验标记。"""
    _VALIDATION_DONE["v"] = False


def resolve_port(component):
    return Config.get().resolve_port(component)


def cfg():
    return Config.get()
