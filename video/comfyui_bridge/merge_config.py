# -*- coding: utf-8 -*-
"""把 ADD-to-video-config.json 里的本地组追加进 video-config.json。

默认 dry-run 只打印将做的改动；加 --apply 才写盘，写前自动备份。
  python merge_config.py            # 预览
  python merge_config.py --apply    # 备份 + 合并
  python merge_config.py --apply --no-global   # 只加组，不改全局超时
"""
import argparse
import datetime
import json
import shutil
from pathlib import Path

HERE = Path(__file__).parent
CFG = HERE.parent / "video-config.json"
ADD = HERE / "ADD-to-video-config.json"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--no-global", action="store_true", help="不修改 task_max_wait_sec 等全局项")
    args = ap.parse_args()

    cfg = json.loads(CFG.read_text(encoding="utf-8"))
    add = json.loads(ADD.read_text(encoding="utf-8"))
    group = add["group"]
    patch = add.get("global_patch", {})

    names = [g.get("name") for g in cfg.get("groups", [])]
    print("现有组:", names)
    if group["name"] in names:
        print(f"[跳过] 组 {group['name']} 已存在，不重复追加。")
        print("       若要更新，请先手动从 video-config.json 删除该组。")
        return 0

    changes = [f"追加组 {group['name']} (model={group['members'][0]['model']}, order={group['members'][0]['order']})"]
    if not args.no_global:
        for k, v in patch.items():
            old = cfg.get(k)
            if old != v:
                changes.append(f"全局 {k}: {old} -> {v}")

    print("\n将做的改动:")
    for c in changes:
        print("  -", c)

    if not args.apply:
        print("\n[dry-run] 未写盘。确认无误后加 --apply 执行。")
        return 0

    bak = CFG.with_name(
        f"video-config.json.bak-{datetime.datetime.now():%Y%m%d-%H%M%S}-comfyui")
    shutil.copy2(CFG, bak)
    print(f"\n已备份: {bak}")

    cfg.setdefault("groups", []).append(group)
    if not args.no_global:
        cfg.update(patch)
    CFG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"已写入: {CFG}")

    # 回读校验
    chk = json.loads(CFG.read_text(encoding="utf-8"))
    assert any(g.get("name") == group["name"] for g in chk["groups"])
    print("JSON 回读校验通过。重启视频网关后生效。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
