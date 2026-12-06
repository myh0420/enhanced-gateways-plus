# -*- coding: utf-8 -*-
"""
跨网关每日免费额度共享计数器 (多提供商).
- text_image 桶: LLM 网关(novai 组) + 图片网关(novai-image 组) 共享, 每天 10 次.
- video 桶:     视频网关(novai-video 组) 单独, 每天 5 次.
- freetheai 桶: LLM 网关(freetheai 组) 单独, 每天 50 次.

各网关是独立进程, 通过同一个 novai-daily.json + 文件锁做跨进程互斥.
每天 (本地时区日期) 自动重置. 仅对用户请求记账, 不记健康探测.
"""
import os
import json
import time
import threading

try:
    import msvcrt
    _HAVE_MSVC = True
except Exception:
    _HAVE_MSVC = False

BASE = os.path.dirname(os.path.abspath(__file__))
QUOTA_FILE = os.path.join(BASE, "novai-daily.json")
LIMITS = {"text_image": 10, "video": 5, "freetheai": 50}

_local = threading.Lock()


def _day():
    return time.strftime("%Y-%m-%d", time.localtime())


def _load():
    try:
        with open(QUOTA_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def _save(d):
    tmp = QUOTA_FILE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, ensure_ascii=False)
    os.replace(tmp, QUOTA_FILE)


def _reset_if_new_day(d):
    today = _day()
    if d.get("day") != today:
        return {"day": today, "text_image": 0, "video": 0, "freetheai": 0}
    d.setdefault("text_image", 0)
    d.setdefault("video", 0)
    d.setdefault("freetheai", 0)
    return d


def _with_lock(fn):
    """跨进程互斥 (Windows msvcrt 文件锁) + 进程内锁."""
    lock_path = QUOTA_FILE + ".lock"
    lf = None
    try:
        lf = open(lock_path, "w")
        if _HAVE_MSVC:
            try:
                msvcrt.locking(lf.fileno(), msvcrt.LK_LOCK, 1)
            except Exception:
                pass
        with _local:
            return fn()
    finally:
        if lf is not None:
            try:
                if _HAVE_MSVC:
                    msvcrt.locking(lf.fileno(), msvcrt.LK_UNLCK, 1)
            except Exception:
                pass
            try:
                lf.close()
            except Exception:
                pass


def reserve(bucket, n=1):
    """检查并预留 n 次额度. 成功则写入文件.
    返回 (ok: bool, msg: str, used: int, limit: int).
    """
    def _do():
        d = _reset_if_new_day(_load())
        used = d.get(bucket, 0)
        limit = LIMITS.get(bucket, 0)
        rem = limit - used
        if n > rem:
            return (False, "每日免费额度已用尽 (%d/%d), 请明日再试或改用其他免费组"
                    % (used, limit), used, limit)
        d[bucket] = used + n
        _save(d)
        return (True, "", d[bucket], limit)
    return _with_lock(_do)


def release(bucket, n=1):
    """把 reserve 预扣的额度退回 (请求最终失败、没拿到任何上游结果时用)。

    预扣不退的老问题: 一次失败的调用也会白吃 10 次/天 里的一次配额, 撞几次就把
    当天额度耗光。退还有下限 0, 不会把计数推成负数。
    返回 (ok: bool, msg: str, used: int, limit: int)。
    """
    def _do():
        d = _reset_if_new_day(_load())
        used = d.get(bucket, 0)
        new = max(0, int(used) - int(n))
        d[bucket] = new
        _save(d)
        return (True, "", new, LIMITS.get(bucket, 0))
    return _with_lock(_do)


def peek(bucket):
    """只读查询当前用量, 不修改. 返回 (used, limit)."""
    def _do():
        d = _reset_if_new_day(_load())
        return (d.get(bucket, 0), LIMITS.get(bucket, 0))
    return _with_lock(_do)


def summary():
    """返回各桶用量快照, 供监控脚本读取."""
    def _do():
        d = _reset_if_new_day(_load())
        return {
            "day": d.get("day"),
            "text_image": {"used": d.get("text_image", 0), "limit": LIMITS["text_image"]},
            "video": {"used": d.get("video", 0), "limit": LIMITS["video"]},
            "freetheai": {"used": d.get("freetheai", 0), "limit": LIMITS["freetheai"]},
        }
    return _with_lock(_do)


if __name__ == "__main__":
    print(json.dumps(summary(), ensure_ascii=False, indent=2))
