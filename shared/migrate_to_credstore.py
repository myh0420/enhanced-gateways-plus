#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
一次性迁移工具: 把散落在各网关配置里的凭证归集到集中凭证库 (credentials.json)。

做法:
  1. 扫描 llm/image/video 三组配置里每个凭证的明文值
  2. 按明文值去重 -> 分配槽位 id (服务商#序号), 同一个 key 多处复用同一槽位
  3. 槽位 ENC 写入 shared/credentials.json
  4. 每个组凭证 value 改成 "ref:<slot_id>"

用法:
  python migrate_to_credstore.py --dry-run   # 只预览, 不写任何文件
  python migrate_to_credstore.py --apply     # 执行迁移 (脚本会自动备份配置)

安全: key 只以 ENC[...] 落盘, 全程不打印明文 (只显示 sha256 前 8 位指纹)。
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import crypto_dpapi as cd
import gw_core

GATEWAYS_DIR = os.path.dirname(HERE)
CONFIGS = [
    os.path.join(GATEWAYS_DIR, "llm", "gateway-config.json"),
    os.path.join(GATEWAYS_DIR, "image", "image-config.json"),
    os.path.join(GATEWAYS_DIR, "video", "video-config.json"),
]


def fp(val):
    return hashlib.sha256((val or "").encode("utf-8")).hexdigest()[:8]


def resolve_plain(raw, group, log=None):
    """把凭证 value 解析成明文 (兼容 ENC / env: / 明文); 免密返回 ''。"""
    val = cd.resolve_credential_value(raw)
    if (val is None or (val == "" and str(raw).startswith("env:"))):
        if str(raw).startswith("env:"):
            val = gw_core.env_local_value(str(raw)[4:]) or os.environ.get(str(raw)[4:], "")
        else:
            env = group.get("api_key_env", "")
            val = (os.environ.get(env, "") or gw_core.env_local_value(env)) if env else ""
    return val or ""


def provider_of(group_name):
    """从组名推断服务商: 去掉 -image/-video 等后缀。"""
    for suf in ("-image", "-video", "-direct"):
        if group_name.endswith(suf):
            return group_name[: -len(suf)]
    return group_name


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="实际写入 (默认只预览)")
    ap.add_argument("--dry-run", action="store_true", help="只预览")
    args = ap.parse_args()
    apply = args.apply and not args.dry_run

    # 载入现有凭证库 (若已有槽位, 复用其 id 以避免重复)
    store = cd._store_load()
    existing = store.get("credentials", {})

    # 明文 -> slot_id 映射 (先复用库里已有的: 明文相同就直接用那个槽位)
    val2slot = {}
    for sid, meta in existing.items():
        v = cd.cred_get_value(sid)
        if v:
            val2slot.setdefault(v, sid)

    # 扫描所有组
    plans = []            # (path, group, cred, slot_id, provider, plain_val)
    provider_counter = {}  # provider -> 下一个序号
    used_ids = set(existing.keys())
    for path in CONFIGS:
        if not os.path.exists(path):
            continue
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        for g in cfg.get("groups", []):
            gname = g.get("name", "?")
            prov = provider_of(gname)
            for c in g.get("credentials", []) or []:
                raw = c.get("value", "") if isinstance(c, dict) else ""
                # 已是 ref: 的跳过 (幂等)
                if str(raw).startswith("ref:"):
                    continue
                val = resolve_plain(raw, g)
                if not val:
                    continue  # 免密钥 / 未注入的 env, 保持原样
                if val in val2slot:
                    sid = val2slot[val]
                else:
                    # 新槽位: provider#下一个可用序号
                    n = provider_counter.get(prov, 0)
                    while f"{prov}#{n}" in used_ids:
                        n += 1
                    sid = f"{prov}#{n}"
                    provider_counter[prov] = n + 1
                    used_ids.add(sid)
                    val2slot[val] = sid
                plans.append((path, gname, c.get("id", "?"), sid, prov, val))

    # 汇总展示 (只显示指纹)
    print("=== 迁移计划 ===")
    slot_vals = {}
    for path, gname, cid, sid, prov, val in plans:
        slot_vals.setdefault(sid, val)
    for sid in sorted(slot_vals, key=lambda s: (s.split("#")[0], s)):
        locs = [f"{os.path.basename(os.path.dirname(p))}:{g}#{c}"
                for p, g, c, s, _, _ in plans if s == sid]
        print(f"  {sid:22s} fp={fp(slot_vals[sid])}  <- {', '.join(locs)}")
    print(f"\n共 {len(plans)} 个凭证引用, {len(slot_vals)} 个槽位")

    if not apply:
        print("\n[DRY-RUN] 未写入任何文件。加 --apply 执行。")
        return

    # 备份
    ts = time.strftime("%Y%m%d-%H%M%S")
    for path in CONFIGS:
        if os.path.exists(path):
            shutil.copy2(path, path + f".bak-credstore-{ts}")

    # 写入凭证库: 只写真正新增的槽位 (排除占位里 slug 未用的)
    real_slots = {}
    for sid, val in slot_vals.items():
        meta = existing.get(sid, {})
        real_slots[sid] = {
            "value": cd.encrypt(val),   # 统一重新加密, 保证与明文一致
            "label": sid.replace("#", " "),
            "provider": sid.split("#")[0],
            "order": meta.get("order", 0),
        }
    cd.cred_bulk_upsert([
        {"id": sid, "value": m["value"], "label": m["label"],
         "provider": m["provider"], "order": m["order"]}
        for sid, m in real_slots.items()
    ])
    print(f"\n已写入凭证库 {cd.CRED_STORE_PATH} ({len(real_slots)} 槽位)")

    # 改写配置: value -> ref:
    by_path = {}
    for path, gname, cid, sid, prov, _val in plans:
        by_path.setdefault(path, {})[(gname, cid)] = sid
    for path, mapping in by_path.items():
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        changed = 0
        for g in cfg.get("groups", []):
            for c in g.get("credentials", []) or []:
                sid = mapping.get((g.get("name"), c.get("id")))
                if sid:
                    c["value"] = f"ref:{sid}"
                    changed += 1
        cd._atomic_write_json(path, cfg)
        print(f"  改写 {path}: {changed} 处 -> ref:")

    # 校验: 每个被迁移的组凭证都能解析出与迁移前相同的明文
    print("\n=== 迁移后校验 ===")
    ok = True
    for path, gname, cid, sid, prov, _val in plans:
        with open(path, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        g = next((x for x in cfg.get("groups", []) if x.get("name") == gname), None)
        c = next((x for x in (g or {}).get("credentials", []) if x.get("id") == cid), None) if g else None
        if not c or c.get("value") != f"ref:{sid}":
            print(f"  ✗ {gname}#{cid}: ref 未写入"); ok = False; continue
        got = cd.resolve_credential_value(c["value"])
        if not got:
            print(f"  ✗ {gname}#{cid}: ref 解析为空"); ok = False
    # 校验: 所有槽位解密后与迁移前明文一致
    for sid, val in slot_vals.items():
        if cd.cred_get_value(sid) != val:
            print(f"  ✗ 槽位 {sid}: 明文不一致"); ok = False
    print("  全部槽位明文一致 ✓" if ok else "  存在不一致, 请检查!")
    print(f"\n备份后缀: .bak-credstore-{ts}")


if __name__ == "__main__":
    main()
