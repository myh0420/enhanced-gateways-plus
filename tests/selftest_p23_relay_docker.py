#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: LAN 中继双机联调 (用 Docker 容器当第二台机器)  -- 2026-12-07
====================================================================
没有第二台物理机时, 用容器模拟"同网的另一台设备": 容器有自己的 IP, 走的是真实
的 TCP 栈, 用来验证中继的鉴权与透传完全够用。

前置条件:
  1) llm/gateway-config.json 的 security.lan 已启用, 例如:
       "lan": {"enabled": true, "bind_host": "192.168.x.x", "bind_port": 8790,
               "lan_key": "你的中继密钥", "require_client_key": true,
               "client_keys": ["dev-a", "dev-b"], "rate_limit_per_min": 0}
     注意 bind_host 必须是显式私网 IP —— validate_bind_host 明确拒绝 0.0.0.0。
  2) 网关已重启 (中继是启动时拉起的守护线程)。
  3) 本机有 docker 与 nginx:alpine 镜像 (只用它的 busybox wget)。

运行:
  set EG_RELAY_HOST=192.168.0.100
  set EG_RELAY_PORT=8790
  set EG_RELAY_LANK=你的中继密钥
  set EG_RELAY_CKEY=dev-a
  python tests/selftest_p23_relay_docker.py
"""
import os
import subprocess
import sys

HOST_IP = os.environ.get("EG_RELAY_HOST", "192.168.0.100")
PORT = int(os.environ.get("EG_RELAY_PORT", "8790"))
LANK = os.environ.get("EG_RELAY_LANK", "")
CK_A = os.environ.get("EG_RELAY_CKEY", "dev-a")
CK_B = os.environ.get("EG_RELAY_CKEY2", "dev-b")
IMG = os.environ.get("EG_RELAY_IMAGE", "nginx:alpine")

PASS, FAIL = [], []


def check(name, cond, detail=""):
    (PASS if cond else FAIL).append(name)
    print(("PASS " if cond else "FAIL ") + name, "" if cond else str(detail)[:300])


def in_container(cmd):
    """在容器里跑 busybox wget。docker 在本机是 .cmd 包装脚本, 必须经 cmd /c。"""
    p = subprocess.run(["cmd", "/c", "docker", "run", "--rm", IMG, "sh", "-c", cmd],
                       capture_output=True, text=True, encoding="utf-8",
                       errors="replace", timeout=120)
    return (p.stdout or "") + (p.stderr or ""), p.returncode


def get(path, headers):
    h = " ".join("--header='%s: %s'" % (k, v) for k, v in headers.items())
    return in_container("wget -q -S -O - %s 'http://%s:%d%s' 2>&1"
                        % (h, HOST_IP, PORT, path))


def main():
    if not LANK:
        print("跳过: 未设置 EG_RELAY_LANK (需要与 config 里的 lan_key 一致)")
        return 0

    out, _ = get("/healthz", {})
    check("R1 无 lan_key -> 401", "401" in out, out)

    out, _ = get("/healthz", {"X-Lan-Key": "wrong-key"})
    check("R2 错 lan_key -> 401", "401" in out, out)

    out, _ = get("/healthz", {"X-Lan-Key": LANK})
    check("R3 有 lan_key 无 client_key -> 401", "401" in out, out)

    out, _ = get("/healthz", {"X-Lan-Key": LANK, "X-Client-Key": CK_A})
    check("R4 双 key 正确 -> 200 + relay 标记",
          "200" in out and '"relay":true' in out.replace(" ", ""), out)

    out, _ = get("/v1/models", {"X-Lan-Key": LANK, "X-Client-Key": CK_A})
    check("R5 GET /v1/models 透传",
          "200" in out and ('"data"' in out or '"object"' in out), out[:400])
    check("R7 响应头透传 content-type",
          "content-type: application/json" in out.lower(), out[:400])

    procs = []
    for ck in (CK_A, CK_B):
        cmd = ("wget -q -O - --header='X-Lan-Key: %s' --header='X-Client-Key: %s' "
               "'http://%s:%d/v1/models'" % (LANK, ck, HOST_IP, PORT))
        procs.append(subprocess.Popen(
            ["cmd", "/c", "docker", "run", "--rm", IMG, "sh", "-c", cmd],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
            encoding="utf-8", errors="replace"))
    results = []
    for p in procs:
        o, e = p.communicate(timeout=180)
        results.append((p.returncode, (o or "") + (e or "")))
    both_ok = all(rc == 0 and ('"data"' in o or '"object"' in o) for rc, o in results)
    check("R6 两端并发都拿到模型列表", both_ok,
          [(rc, o[:120]) for rc, o in results])

    print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
    return 1 if FAIL else 0


if __name__ == "__main__":
    sys.exit(main())