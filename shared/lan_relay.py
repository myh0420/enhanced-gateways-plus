#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
lan_relay - 局域网中继 (与 dsh-our-free-model 同思路)
===================================================

核心只绑环回 (127.0.0.1), 永不直接暴露到网络。跨机访问由本中继承接:

  同网设备 --lanKey--> 中继(绑显式私网 IP) --换成本地调用--> 核心(127.0.0.1:core_port)

安全属性:
  - 中继用与本地 key 完全不同的 lan_key, 是唯一面向网络的组件;
  - 支持两档:
      可信 LAN      : 仅 lan_key
      不可信设备    : lan_key + 每设备 client_key + 可选限流
  - 环路保护: 携带 X-Relay-Hop 的请求直接 508 (防自环);
  - 中继面极小: 只透传 /v1/* 模型接口, 不暴露 /admin / /status / /files;
  - 流式透传: 用 chunked 编码转发上游 SSE/流式响应, 不缓冲。

用法 (在网关 main 里):
    from lan_relay import start_relay
    if (CFG.get("security") or {}).get("lan", {}).get("enabled"):
        start_relay(CFG["security"]["lan"], core_port=port)
"""

import json
import threading
import collections
import http.client
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import gw_core

LOG = logging.getLogger("lan_relay")

_HOP_HEADER = "X-Relay-Hop"
_RELAY_AUTH_HEADERS = (
    "authorization", "x-api-key", "x-lan-key", "x-client-key",
    "proxy-authorization",
)


def _extract_key(headers, header_name):
    auth = (headers.get("Authorization") or "") if headers else ""
    if header_name == "authorization" and auth:
        a = auth.strip()
        if a.lower().startswith("bearer "):
            return a[7:].strip() or None
        return a or None
    v = (headers.get(header_name) or "") if headers else ""
    v = v.strip()
    return v or None


class _RateLimiter:
    """极简滑动窗口限流: 每客户端 IP 最近 60s 内最多 n 次。"""

    def __init__(self, per_minute):
        self.per_minute = int(per_minute or 0)
        self._lock = threading.Lock()
        self._hits = collections.defaultdict(lambda: collections.deque())

    def allow(self, ident):
        if self.per_minute <= 0:
            return True
        now = gw_core.time.time()
        dq = self._hits[ident]
        with self._lock:
            while dq and dq[0] <= now - 60:
                dq.popleft()
            if len(dq) >= self.per_minute:
                return False
            dq.append(now)
            return True

    def sweep(self):
        now = gw_core.time.time()
        with self._lock:
            for k in list(self._hits.keys()):
                dq = self._hits[k]
                while dq and dq[0] <= now - 60:
                    dq.popleft()
                if not dq:
                    del self._hits[k]


class RelayHandler(BaseHTTPRequestHandler):
    """局域网中继请求处理器。"""
    protocol_version = "HTTP/1.1"
    server_version = "lan-relay/1.0"

    def log_message(self, fmt, *args):
        try:
            LOG.info("LAN-RELAY %s", fmt % args)
        except Exception:
            pass

    # ---- 帮助 ----
    def _deny(self, code, msg):
        try:
            body = json.dumps({"error": {"message": msg}}).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _ok(self, obj):
        try:
            body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except Exception:
            pass

    def _handle(self, method):
        cfg = self.server.relay_cfg
        # 1) 环路保护
        if self.headers.get(_HOP_HEADER):
            self._deny(508, "loop detected")
            return
        # 2) lan_key (中继与本地 key 隔离)
        lan_keys = gw_core.resolve_security_keys([cfg.get("lan_key")] if cfg.get("lan_key") else [])
        if not lan_keys:
            self._deny(401, "lan relay enabled but no lan_key configured")
            return
        lk = _extract_key(self.headers, "authorization") or _extract_key(self.headers, "x-lan-key")
        if not (lk and any(gw_core._safe_equal(lk, k) for k in lan_keys)):
            self._deny(401, "missing or invalid lan_key")
            return
        # 3) 不可信设备档: 每设备 client_key
        if cfg.get("require_client_key"):
            ck_keys = gw_core.resolve_security_keys(cfg.get("client_keys") or [])
            if not ck_keys:
                self._deny(401, "client_key required but none configured")
                return
            ck = _extract_key(self.headers, "x-client-key")
            if not (ck and any(gw_core._safe_equal(ck, k) for k in ck_keys)):
                self._deny(401, "missing or invalid client_key")
                return
        # 4) 限流
        rpm = int(cfg.get("rate_limit_per_min") or 0)
        if rpm > 0 and not self.server.rate_limiter.allow(self.client_address[0]):
            self._deny(429, "rate limited")
            return
        # 5) 路径白名单: 只透传 /v1/* 模型接口
        path = (self.path or "/").split("?", 1)[0]
        if path == "/healthz" or path.startswith("/healthz"):
            self._ok({"ok": True, "relay": True})
            return
        if not path.startswith("/v1/"):
            self._deny(404, "relay only proxies /v1/* model endpoints")
            return
        # 6) 反代到环回核心 (chunked 流式透传)
        self._proxy(method, cfg)

    def _proxy(self, method, cfg):
        core_host = "127.0.0.1"
        core_port = int(cfg.get("core_port") or 0)
        if core_port <= 0:
            self._deny(502, "relay misconfigured: core_port missing")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length) if length > 0 else b""
        fwd = {}
        for k, v in self.headers.items():
            lk = k.lower()
            if lk in _RELAY_AUTH_HEADERS or lk in ("host", "content-length",
                                                   "transfer-encoding", "connection",
                                                   "keep-alive", _HOP_HEADER.lower()):
                continue
            fwd[k] = v
        fwd[_HOP_HEADER] = "1"
        try:
            conn = http.client.HTTPConnection(core_host, core_port, timeout=600)
            conn.request(method, self.path, body=body, headers=fwd)
            resp = conn.getresponse()
            self.send_response(resp.status)
            for k, v in resp.getheaders():
                lk = k.lower()
                if lk in ("transfer-encoding", "content-length", "connection",
                          "keep-alive", _HOP_HEADER.lower()):
                    continue
                self.send_header(k, v)
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(b"%X\r\n" % len(chunk))
                self.wfile.write(chunk)
                self.wfile.write(b"\r\n")
            self.wfile.write(b"0\r\n\r\n")
            conn.close()
        except Exception as e:
            try:
                self._deny(502, "relay upstream error: %s" % e)
            except Exception:
                pass

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")


class RelayServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, server_address, handler, relay_cfg):
        super().__init__(server_address, handler)
        self.relay_cfg = relay_cfg
        self.rate_limiter = _RateLimiter(relay_cfg.get("rate_limit_per_min") or 0)


def start_relay(lan_cfg, core_port, log=None):
    """
    启动 LAN 中继 (同进程守护线程)。返回 RelayServer 实例; 失败返回 None。

    lan_cfg 字段:
      bind_host        (必填) 显式私网 IP, 绝不 0.0.0.0
      bind_port        (必填) 中继监听端口
      lan_key          (必填) env:XXX / ENC[...] / 明文
      require_client_key (可选) 不可信设备档
      client_keys      (可选) 每设备 key 列表
      rate_limit_per_min (可选) 不可信设备档限流
    """
    log = log or LOG
    bind_host = (lan_cfg or {}).get("bind_host") or ""
    bind_port = int((lan_cfg or {}).get("bind_port") or 0)
    if not bind_host or bind_port <= 0:
        log.error("LAN 中继未启动: bind_host/bind_port 未配置")
        return None
    ok, reason = gw_core.validate_bind_host(bind_host)
    if not ok:
        log.error("LAN 中继未启动: 绑定地址 %r 被拒 —— %s", bind_host, reason)
        return None
    cfg = dict(lan_cfg)
    cfg["core_port"] = int(core_port)
    try:
        srv = RelayServer((bind_host, bind_port), RelayHandler, cfg)
    except OSError as e:
        log.error("LAN 中继绑定 %s:%d 失败: %s", bind_host, bind_port, e)
        return None

    def _serve():
        try:
            srv.serve_forever()
        except Exception as e:
            log.error("LAN 中继服务异常退出: %s", e)

    t = threading.Thread(target=_serve, name="lan-relay", daemon=True)
    t.start()
    log.info("LAN 中继已启动: http://%s:%d (lanKey 鉴权, 透传 127.0.0.1:%d 的 /v1/*)",
             bind_host, bind_port, core_port)
    print("[LAN 中继] 已启动 http://%s:%d (lanKey 鉴权, 透传核心 /v1/*)" % (bind_host, bind_port))
    return srv


def stop_relay(srv):
    if srv is not None:
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
