#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
auto_discover.py  --  免 key 免注册的免费 provider 自动发现

机制 (白名单式, 非全网盲扫):
  网关调用每个上游时强依赖组的 kind/endpoint 协议类型, 无法"发现未知源",
  因此这里用一份"已知免 key 免费源目录"(各网关配置里的 auto_discover.catalog).
  本脚本在网关每次 fresh-start 时运行, 对每个 enabled 候选:
    1. 探测: 可达 + 免 key (不带 Authorization 也能 200) + 能拿到模型列表
    2. 成功 -> 自动建组 (credentials=[], auto_discovered=true) 或接管更新同名组
    3. 失败 -> 不建组; 若已有同名 auto_discovered 组只记 _discover_error, 不改 enabled

特点:
  - 纯标准库 (urllib/json/os), 零第三方依赖
  - 写回配置时原子替换 + 备份 (.bak-auto-discover-*), 不污染网关自身 .bak
  - 只动 auto_discovered 组, 绝不改写你手动维护的组 (除非显式 takeover=true)

用法:
  python auto_discover.py --gateway <网关目录> [--dry-run]
"""
import argparse
import glob
import json
import os
import sys
import time
import socket
import urllib.request
import urllib.error

TIMEOUT = 15  # 单次探测超时(秒), 避免拖慢启动


def log(msg):
    print("[auto-discover %s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


# ---- 强制直连: 清掉继承来的本地代理, 否则出站会绕道 127.0.0.1:52738 ----
for _k in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_k, None)
os.environ["NO_PROXY"] = "*"
os.environ["no_proxy"] = "*"


def find_config(gw_dir):
    cands = sorted(glob.glob(os.path.join(gw_dir, "*-config.json")))
    cands = [c for c in cands if "auto_discover" not in os.path.basename(c)]
    return cands[0] if cands else None


def http_get(url, timeout=TIMEOUT):
    """返回 (status, body). status=0 表示连接失败/超时."""
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "gateway-auto-discover/1.0",
                 "Accept": "application/json"},
        method="GET")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read().decode("utf-8", "replace")
        except Exception:
            return e.code, ""
    except (urllib.error.URLError, socket.timeout, ConnectionError, OSError) as e:
        return 0, repr(e)


def probe_models(base_url, models_path):
    """探测带标准 /models 端点的源 (OpenAI 兼容).
    免 key 验证: 不带 Authorization 请求, 200 且能解析 data[].id -> 成功;
    401/403 -> 需要 key (不是免 key); 其它 -> 不可用."""
    url = base_url.rstrip("/") + "/" + (models_path or "/models").lstrip("/")
    st, body = http_get(url)
    if st != 200:
        if st in (401, 403):
            return False, "requires auth (HTTP %d) -> not keyless" % st
        return False, "models probe HTTP %d" % st
    try:
        data = json.loads(body)
    except Exception as e:
        return False, "models JSON parse error: %r" % e
    ids = [m.get("id") for m in data.get("data", []) if m.get("id")]
    if not ids:
        return False, "no models in /models response"
    return True, ids


def probe_reachable(base_url):
    """对手工列 models 的源 (无标准 /models): 只检查主机可达.
    任意 HTTP 响应 (含 4xx) 都算可达; 仅连接失败/超时算失败."""
    url = base_url.rstrip("/") + "/"
    st, _ = http_get(url)
    if st == 0:
        return False, "unreachable / timeout"
    return True, str(st)


def _caps_for_kind(kind):
    """由组的 kind 推导任务能力标签, 供自动发现的成员盖 capabilities(避免被
    accept_capabilities 误杀)。kind 形如 image / video / audio / llm / text。"""
    k = (kind or "").lower()
    if "image" in k:
        return ["image"]
    if "video" in k:
        return ["video"]
    if "audio" in k:
        return ["audio"]
    return ["text"]


def discover_one(entry):
    """返回 (group_dict, None) 成功; (False/None, err) 失败/跳过."""
    name = entry.get("name")
    base_url = (entry.get("base_url") or "").strip()
    kind = entry.get("kind")
    endpoint = entry.get("endpoint")
    models_path = entry.get("models_path")
    manual_models = entry.get("models") or []
    cost = entry.get("cost", "free")  # free=可探测; paid=绝不探测网络
    if not (name and base_url and kind):
        return None, "missing name/base_url/kind"
    if cost == "paid":
        # 付费源: 绝不主动探测 (建任务即扣费且不可逆, 见 ai-drama-pipeline 4354 分事故).
        # 仅当已提供模型清单时, 直接建组(默认 disabled, 等用户填 key 后启用).
        if not manual_models:
            return None, "paid source without manual models list (skip probe)"
        model_ids = manual_models
        log("paid source %s: skip probe, build group disabled (models=%d)",
            name, len(model_ids))
    elif models_path:
        ok, res = probe_models(base_url, models_path)
        if not ok:
            return False, res
        model_ids = res
    else:
        ok, res = probe_reachable(base_url)
        if not ok:
            return False, res
        model_ids = manual_models
        if not model_ids:
            return False, "no models_path and no manual models"
    if cost == "paid":
        # 付费源: 不写免 key 凭证, 默认禁用, 等用户填 key 后手动启用
        group = {
            "name": name,
            "base_url": base_url,
            "kind": kind,
            "endpoint": endpoint,
            "credentials": [],
            "members": [{"model": m, "order": i + 1,
                         "capabilities": _caps_for_kind(kind)}
                        for i, m in enumerate(model_ids)],
            "enabled": False,
            "auto_discovered": True,
            "_note": entry.get("note") or "auto-discovered paid provider (disabled, add key to enable)",
        }
    else:
        group = {
            "name": name,
            "base_url": base_url,
            "kind": kind,
            "endpoint": endpoint,
            "credentials": [{"id": "anon", "value": "", "order": 0}],
            "members": [{"model": m, "order": i + 1,
                         "capabilities": _caps_for_kind(kind)}
                        for i, m in enumerate(model_ids)],
            "enabled": True,
            "auto_discovered": True,
            "_note": entry.get("note") or "auto-discovered keyless free provider",
        }
    return group, None


def _has_real_cred(g):
    """组内是否存在真实(非空)凭证. 免 key 的 anon 凭证不算真实凭证."""
    for c in (g.get("credentials") or []):
        if str(c.get("value") or "").strip():
            return True
    return False


def apply_discovery(cfg, catalog):
    results = []
    groups = cfg.setdefault("groups", [])
    # 用户在面板里删掉的组名记进 auto_discover.exclude, 否则下次启动又被探测加回来
    excluded = set((cfg.get("auto_discover") or {}).get("exclude") or [])
    for entry in catalog:
        if entry.get("name") in excluded:
            results.append((entry.get("name", "?"), "skipped (excluded by user)"))
            continue
        if not entry.get("enabled", True):
            results.append((entry.get("name", "?"), "skipped (disabled in catalog)"))
            continue
        grp, err = discover_one(entry)
        if not grp:  # 探测失败或配置缺失
            name = entry.get("name", "?")
            # 若已有同名 auto_discovered 组 -> 只记录失败, 不改 enabled。
            # 以前这里直接 enabled=False: 开机时一次网络抖动/上游 30s 超时,
            # 就把整组从候选池里静默摘掉, 之后必须重启才会回来, 而界面上
            # 只看到"组没了"。可用性交给冷却和请求期探测判断。
            for g in groups:
                if g.get("name") == name and g.get("auto_discovered"):
                    g["_discover_error"] = err
                    g["_discover_failed_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
            results.append((name, "probe FAILED (group left enabled): %s" % err))
            continue
        name = grp["name"]
        takeover = entry.get("takeover", False)
        for g in groups:
            if g.get("name") == name:
                if takeover or g.get("auto_discovered"):
                    # 接管/更新: 刷新安全字段, 不破坏手动组的 members/kind/endpoint
                    g["auto_discovered"] = True
                    if entry.get("cost") == "paid":
                        # 付费源: 绝不注入免 key 凭证, 保持禁用
                        g["_note"] = grp.get("_note") or g.get("_note")
                    else:
                        # 只在没有真实凭证时才回填 anon 免 key 凭证,
                        # 避免每次启动把用户手动加进组的 key 冲掉
                        if not _has_real_cred(g):
                            g["credentials"] = [{"id": "anon", "value": "", "order": 0}]
                        # 尊重用户在面板里的手动停用: 置了 _user_disabled 就不强行重新启用
                        if g.get("_user_disabled"):
                            pass
                        else:
                            g["enabled"] = True
                        g["_note"] = grp.get("_note") or g.get("_note")
                    g.pop("_discover_error", None)
                    # takeover 也允许刷新 base_url (若 catalog 指定的更权威)
                    if entry.get("base_url"):
                        g["base_url"] = entry["base_url"]
                else:
                    # 手动组同名且未声明 takeover -> 不覆盖, 仅补标记(可选)
                    pass
                results.append((name, "updated (takeover)" if takeover else "updated"))
                break
        else:
            groups.append(grp)
            results.append((name, "ADDED"))
    return results


def save_atomic(cfg, path, backup=True, max_backups=5):
    if backup:
        import shutil
        bak = path + ".bak-auto-discover-%s" % time.strftime("%Y%m%d-%H%M%S")
        shutil.copy2(path, bak)
        olds = sorted(glob.glob(path + ".bak-auto-discover-*"))
        for o in olds[:-max_backups]:
            try:
                os.remove(o)
            except OSError:
                pass
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--gateway", required=True, help="网关目录 (含 *-config.json)")
    ap.add_argument("--dry-run", action="store_true", help="只探测不写盘")
    args = ap.parse_args()

    # Windows .bat 常用 %~dp0 (末尾自带反斜杠) 传参:
    # --gateway "%GW%" 展开后结尾是 \", CRT 会把它解析成字面引号,
    # Python 收到的路径会多一个 " 。这里统一清洗, 兼容旧脚本调用方式。
    raw_gateway = args.gateway.strip().strip('"').rstrip("\\/")
    gw = os.path.abspath(raw_gateway)
    if not os.path.isdir(gw):
        log("gateway dir not found: %s" % gw)
        return 1
    cfg_path = find_config(gw)
    if not cfg_path:
        log("no *-config.json found in %s" % gw)
        return 1

    try:
        cfg = json.load(open(cfg_path, encoding="utf-8"))
    except Exception as e:
        log("config parse error: %r" % e)
        return 1

    ad = cfg.get("auto_discover") or {}
    if not ad.get("enabled", True):
        log("auto_discover disabled in %s, skip" % os.path.basename(cfg_path))
        return 0
    catalog = ad.get("catalog") or []
    if not catalog:
        log("catalog empty in %s, skip" % os.path.basename(cfg_path))
        return 0

    log("config=%s  catalog=%d entries" % (os.path.basename(cfg_path), len(catalog)))
    results = apply_discovery(cfg, catalog)
    for name, status in results:
        log("  %-24s %s" % (name, status))

    if args.dry_run:
        log("dry-run: NOT writing to disk")
        return 0

    save_atomic(cfg, cfg_path)
    log("written: %s" % cfg_path)
    return 0


if __name__ == "__main__":
    sys.exit(main())
