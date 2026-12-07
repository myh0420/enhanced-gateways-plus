"""主备域名守卫 (host_guard)。

场景：agnes 国际站有主域名 `apihub.agnes-ai.com` 与备用域名 `apihub.agnes-ai.cn`，
同后端、同 key 池。主域名随时可能被网络层掐掉——2026-12-07 实测：公共 DNS 返回
Facebook 段地址（DNS 污染），DoH 拿到的真实 IP TCP 能连、但 TLS 握手被 RST（SNI 级
阻断，写 hosts 无效）。这种故障不是"上游挂了"，换域名立刻就通。

目标：平时走正式域名；正式域名不通时自动切备用；恢复后自动回切。key、请求、重试
语义都不动。

刻意不做的事：
- 不改请求体、不改重试策略、不改 key 选择——只决定"这一轮往哪个域名发"。
- 不写回配置文件：切域名是运行时状态，落盘会把一次临时故障固化成"本机配置差异"，
  以后同步仓库时反而更难判断哪些是真实配置。
- 不在请求路径上探测：探测全部在后台线程，请求永远不会因为探测而变慢。
- 不做业务级判定：只判"这个域名能不能建立 TLS"，不判余额/限流/模型可用性。

配置（写在各网关 config 的组上，全部可选）：

    "base_urls": ["https://apihub.agnes-ai.com/v1",
                  "https://apihub.agnes-ai.cn/v1"],
    "host_guard": {"enabled": true, "probe_ttl_sec": 60, "probe_timeout_sec": 2.5}

`base_urls` 按优先级排列，第一个是正式域名。没有 `base_urls` 的组完全不受影响。
视频组的 `poll.url` 会跟随切到同一个域名（只换 origin，路径与查询原样保留）。
"""
import json
import os
import socket
import ssl
import threading
import time
import urllib.parse

_LOCK = threading.Lock()
_CACHE = {}          # "host:port" -> (ok: bool, expires_at: float)
_STATE = {}          # 组名 -> {"base_url":..., "host":..., "healthy":..., "changed_at":...}
_LOG = None
_started = False

# 证书校验关掉：这是连通性探测，不是信任判定。某些站点证书过期/自签时，
# 校验失败会被误判成"域名挂了"，反而把请求切走。SNI 阻断不依赖校验证书就能暴露
# （握手阶段就被 RST）。
_CTX = ssl.create_default_context()
_CTX.check_hostname = False
_CTX.verify_mode = ssl.CERT_NONE


def set_logger(fn):
    """注入日志函数（各网关的 LOG.info 风格），不注入就静默。"""
    global _LOG
    _LOG = fn


def _log(msg, *args):
    if _LOG:
        try:
            _LOG(msg, *args)
        except Exception:
            pass


def _probe(url, timeout):
    """能不能和这个域名建好 TLS（https）或 TCP（http）。不校验证书。

    逐个地址试、每个地址单独限时：域名被 DNS 污染时 getaddrinfo 会返回一堆
    不相干地址，每个都按总超时去连会把探测拖到十几秒。这里单地址上限压到
    1.5s，且最多试 4 个地址，保证"坏域名快速判死、好域名不受影响"。
    """
    try:
        u = urllib.parse.urlsplit(url)
        host = u.hostname
        if not host:
            return False
        port = u.port or (443 if u.scheme == "https" else 80)
        infos = socket.getaddrinfo(host, port, 0, socket.SOCK_STREAM)
    except Exception:
        return False
    per = min(float(timeout or 2.5), 1.5)
    tried = 0
    for fam, typ, proto, _canon, sa in infos:
        if tried >= 4:
            break
        tried += 1
        s = None
        try:
            s = socket.socket(fam, typ, proto)
            s.settimeout(per)
            s.connect(sa)
            if u.scheme == "https":
                with _CTX.wrap_socket(s, server_hostname=host):
                    return True
            return True
        except Exception:
            continue
        finally:
            if s is not None:
                try:
                    s.close()
                except Exception:
                    pass
    return False


def healthy(url, ttl=60.0, timeout=2.5):
    """带 TTL 缓存的健康判定。TTL 内重复调用不再探测。"""
    try:
        u = urllib.parse.urlsplit(url)
        key = "%s:%s" % (u.hostname, u.port or (443 if u.scheme == "https" else 80))
    except Exception:
        return False
    now = time.time()
    with _LOCK:
        c = _CACHE.get(key)
        if c and c[1] > now:
            return c[0]
    ok = _probe(url, timeout)
    with _LOCK:
        _CACHE[key] = (ok, now + max(5.0, float(ttl)))
    return ok


def _pick(urls, ttl, timeout):
    """并发探测所有候选域名再按优先级取第一个通的。

    串行探测在"主域名被 DNS 污染"时会很慢：污染返回多个 Facebook 段地址，
    逐个连超时累加起来能到七八秒。并发之后最坏也就是一个超时周期。
    """
    results = {}

    def run(u):
        results[u] = healthy(u, ttl, timeout)

    ths = [threading.Thread(target=run, args=(u,), daemon=True) for u in urls]
    for t in ths:
        t.start()
    for t in ths:
        t.join(timeout + 1.0)
    for u in urls:
        if results.get(u):
            return u, True
    return None, False


def _follow_poll(group, chosen):
    """视频组的轮询地址跟着换域名：只换 origin，路径/查询保持原样。"""
    poll = group.get("poll")
    if not isinstance(poll, dict) or not poll.get("url"):
        return
    orig = poll.get("_origin_url") or poll["url"]
    poll["_origin_url"] = orig
    o = urllib.parse.urlsplit(orig)
    c = urllib.parse.urlsplit(chosen)
    poll["url"] = urllib.parse.urlunsplit((c.scheme, c.netloc, o.path, o.query, o.fragment))


def apply_group(group):
    """给单个组挑域名。返回 True 表示这次发生了切换。"""
    if not isinstance(group, dict):
        return False
    urls = [u for u in (group.get("base_urls") or []) if u]
    if not urls:
        return False
    hcfg = group.get("host_guard") or {}
    if not hcfg.get("enabled", True):
        return False
    ttl = float(hcfg.get("probe_ttl_sec") or 60)
    timeout = float(hcfg.get("probe_timeout_sec") or 2.5)

    cur = group.get("base_url") or ""
    with _LOCK:
        first = (group.get("name") not in _STATE)
    chosen, ok = _pick(urls, ttl, timeout)
    if not chosen:
        # 全都不通：保持现状，别在两个坏域名之间来回跳（切换没有任何收益，
        # 只会把日志刷满、把请求在坏域名之间倒来倒去）。
        chosen = cur or urls[0]
    name = group.get("name") or "?"
    changed = (chosen != cur)
    if changed:
        _log("host_guard: 组 %s 域名 %s -> %s (%s)", name, cur or "-", chosen,
             "探测通过" if ok else "全部不可达, 暂留")
        group["base_url"] = chosen
    elif first:
        # 首次且没切换也记一条, 否则日志里看不出守卫到底生效没
        _log("host_guard: 组 %s 使用 %s (探测%s)", name, chosen,
             "通过" if ok else "全部失败, 保持现状")
    _follow_poll(group, chosen)
    with _LOCK:
        _STATE[name] = {"base_url": chosen, "healthy": bool(ok),
                        "changed_at": time.time() if changed else
                        (_STATE.get(name) or {}).get("changed_at")}
    return changed


def apply_all(cfg):
    """给配置里所有带 base_urls 的组挑域名。可反复调用，幂等。"""
    n = 0
    for g in (cfg or {}).get("groups") or []:
        try:
            if apply_group(g):
                n += 1
        except Exception as e:
            _log("host_guard: 组 %s 处理失败 %r", (g or {}).get("name"), e)
    return n


def start_watcher(cfg_getter, interval=15.0):
    """后台线程周期性重挑域名。idle 时不占 CPU，探测有 TTL 缓存。"""
    global _started
    if _started:
        return None
    _started = True

    def loop():
        while True:
            try:
                cfg = cfg_getter()
                if cfg:
                    apply_all(cfg)
            except Exception as e:
                _log("host_guard: 巡检异常 %r", e)
            time.sleep(max(5.0, float(interval)))

    t = threading.Thread(target=loop, daemon=True, name="host-guard")
    t.start()
    _log("host_guard: 巡检线程已启动 (每 %.0fs)", interval)
    return t


def snapshot():
    """给 /status 与面板用：每个组当前用哪个域名、是否探测通过。"""
    with _LOCK:
        return {k: dict(v) for k, v in _STATE.items()}