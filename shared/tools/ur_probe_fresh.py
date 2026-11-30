#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""直连 UnoRouter 测 3 个从未调用过的 :free 文本模型, 判断是全局限流还是单模型限流."""
import json, os, re, time, urllib.request, urllib.error

# Enhanced Gateways: 只读本项目自己的密钥文件
_EG_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_ENV_FILE = os.path.join(_EG_ROOT, "shared", "env.local.bat")

KEY = None
for cand in (_ENV_FILE,):
    try:
        txt = open(cand, encoding="utf-8", errors="ignore").read()
        m = re.search(r"UNOROUTER_API_KEY=([^\r\n]+)", txt)
        if m:
            KEY = m.group(1).strip()
            break
    except Exception:
        pass
print("key:", bool(KEY))

BASE = "https://api.unorouter.com/v1/chat/completions"
# 这些是本会话从未调用过的模型
MODELS = ["cohere-command-a:free", "mercury-2:free", "codestral-latest:free",
          "minimax-m2:free", "granite-4.0-micro:free"]

for mid in MODELS:
    body = json.dumps({"model": mid, "messages": [{"role": "user", "content": "say hi"}],
                       "max_tokens": 16}).encode()
    req = urllib.request.Request(BASE, data=body,
        headers={"Authorization": "Bearer %s" % KEY, "Content-Type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            t = r.read().decode("utf-8", "replace")
            print("[200] %-28s -> %s" % (mid, t[:160].replace("\n", " ")))
    except urllib.error.HTTPError as e:
        hdr = {k: v for k, v in e.headers.items() if "ratelimit" in k.lower() or k.lower() == "retry-after"}
        b = e.read().decode("utf-8", "replace")[:200]
        print("[%s] %-28s hdr=%s %s" % (e.code, mid, hdr, b.replace("\n", " ")))
    except Exception as ex:
        print("[ERR] %-28s %r" % (mid, ex))
    time.sleep(2)
