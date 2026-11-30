# -*- coding: utf-8 -*-
"""
core/router.py -- 端点注册表 (Registry 模式)

取代原来三个网关 Handler.do_GET / do_POST 里的 `if/elif endswith` 大杂烩。

用法::

    from core.router import Router
    ROUTER = Router("llm")

    @ROUTER.get("/healthz", "/", exact=True)
    def healthz(h, ctx):
        h._send(200, {"ok": True})

    @ROUTER.post("/admin/sync")
    def sync(h, ctx):
        h._send(200, run_auto_sync("manual"))

    # Handler 内:
    fn = ROUTER.dispatch("GET", self.path)
    if fn:
        fn(self, ctx)
    else:
        self._send(404, {"error": "not found"})

匹配语义:
  - exact=True  : path 完全相等 (去掉尾部斜杠后比较)
  - exact=False : path.rstrip("/").endswith(pattern)  —— 与旧代码保持一致,
                  这样 /v1/status 和 /status 都能命中同一个注册项
"""
import threading


class Route:
    __slots__ = ("method", "patterns", "func", "exact", "name")

    def __init__(self, method, patterns, func, exact):
        self.method = method
        self.patterns = tuple(patterns)
        self.func = func
        self.exact = exact
        self.name = getattr(func, "__name__", "<?>")

    def matches(self, method, path):
        if method != self.method:
            return False
        # 保留 query 供具体 handler 解析 (如 /v1/videos/<id>?wait=30),
        # 匹配只用 path 部分。
        raw_path = path.split("?", 1)[0]
        p = raw_path.rstrip("/") or "/"
        for pat in self.patterns:
            if pat.endswith("*"):          # 前缀匹配: /files/* , /v1/videos/*
                if raw_path.startswith(pat[:-1]):
                    return True
            elif self.exact:
                if p == pat.rstrip("/") or p == pat:
                    return True
            elif p.endswith(pat):          # 后缀匹配 (兼容旧代码的 endswith 语义)
                return True
        return False


class Router:
    """线程安全的端点注册表。"""

    def __init__(self, name="gateway"):
        self.name = name
        self._routes = []
        self._lock = threading.Lock()

    def register(self, method, patterns, func, exact=False):
        if isinstance(patterns, str):
            patterns = (patterns,)
        with self._lock:
            self._routes.append(Route(method.upper(), patterns, func, exact))
        return func

    def get(self, *patterns, exact=False):
        def deco(fn):
            return self.register("GET", patterns, fn, exact)
        return deco

    def post(self, *patterns, exact=False):
        def deco(fn):
            return self.register("POST", patterns, fn, exact)
        return deco

    def dispatch(self, method, path):
        """返回匹配到的处理函数, 没有则返回 None。后注册的优先 (便于增强层覆盖)。"""
        with self._lock:
            routes = list(self._routes)
        for r in reversed(routes):
            if r.matches(method, path):
                return r.func
        return None

    def table(self):
        """给 /admin/routes 之类的调试端点用。"""
        with self._lock:
            return [
                {"method": r.method, "patterns": list(r.patterns),
                 "handler": r.name, "exact": r.exact}
                for r in self._routes
            ]
