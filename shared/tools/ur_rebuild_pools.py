#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""按 UnoRouter 官方 supported_endpoint_types 重建聊天池 / 图片池。

规则:
  - 端点类型含 image-generation 或 aihorde  -> 图片模型 (图片网关)
  - 仅含 openai, 且不是 embedding/rerank/tts -> 对话模型 (LLM 网关)
"""
import json, os, re, shutil, time

# Enhanced Gateways: 全部路径相对本项目推导, 绝不指向原 gateways/ 目录
# (否则误运行会改写原项目的配置)
_EG_ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
CATALOG = os.path.join(_EG_ROOT, "shared", "tools", "ur_models_full.json")
LLM_CFG = os.path.join(_EG_ROOT, "llm", "gateway-config.json")
IMG_CFG = os.path.join(_EG_ROOT, "image", "image-config.json")

NON_CHAT = ("embed", "rerank", "tts", "whisper", "asr", "moderation")

data = json.load(open(CATALOG, encoding="utf-8")).get("data", [])

chat, image = [], []
for m in data:
    mid = m.get("id") or ""
    if not mid.endswith(":free"):
        continue
    ets = [str(x).lower() for x in (m.get("supported_endpoint_types") or [])]
    low = mid.lower()
    if any(e in ("image-generation", "aihorde") for e in ets):
        image.append(m)
    elif "openai" in ets and not any(k in low for k in NON_CHAT):
        chat.append(m)
    # 其余 (纯 embedding 服务等) 丢弃

print("chat pool:", len(chat))
print("image pool:", len(image))

def member(m, order):
    return {
        "model": m["id"],
        "vision": 1 if "vl" in m["id"].lower() or "vision" in m["id"].lower() else 0,
        "tools": 0,
        "ctx": int(m.get("context_length") or 0),
        "reasoning": 0,
        "order": order,
    }

def rebuild(path, models, base_order):
    cfg = json.load(open(path, encoding="utf-8"))
    grp = next((g for g in cfg["groups"] if g["name"] == "unorouter"), None)
    if grp is None:
        raise SystemExit("no unorouter group in " + path)
    grp["members"] = [member(m, base_order + i) for i, m in enumerate(models)]
    bak = path + ".bak-rebuild-" + time.strftime("%Y%m%d-%H%M%S")
    shutil.copy2(path, bak)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)
    import os
    os.replace(tmp, path)
    print("rebuilt", path, "->", len(grp["members"]), "members (backup:", bak, ")")
    return grp

g1 = rebuild(LLM_CFG, chat, 1000)
g2 = rebuild(IMG_CFG, image, 5000)

# 确保图片组也带 managed:false (若有健康巡检则跳过探测)
cfg2 = json.load(open(IMG_CFG, encoding="utf-8"))
g = next(g for g in cfg2["groups"] if g["name"] == "unorouter")
if g.get("managed") is not False:
    g["managed"] = False
    with open(IMG_CFG, "w", encoding="utf-8") as f:
        json.dump(cfg2, f, ensure_ascii=False, indent=2)
    print("set managed=false on image unorouter group")

print("\nchat sample:", [m["model"] for m in g1["members"][:8]])
print("image sample:", [m["model"] for m in g2["members"][:8]])
