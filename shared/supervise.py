#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""supervise - 网关守护进程 (崩溃自动重启)
==========================================
面板此前用 `python xxx-gateway.py` 直接拉起网关: 进程一崩就没人管, 8797 就这样
变成"裸进程"。`start-llm.bat` 里的 `:LOOP` 只对双击 bat 的启动方式有效, 面板
拉起时根本不经过它。

这个守护进程补上这一层, 与 start-*.bat 的语义保持一致:
  - 子进程非 0 退出 -> 等待退避后重启 (3s -> 5s -> 10s -> 30s -> 60s 封顶)
  - 子进程正常退出 (code 0) -> 不再重启, 守护进程一起退出
  - 见到 .stop-gateway -> 杀掉子进程, 删掉哨兵, 退出 (与面板 Stop 的语义一致)
  - 连续快速失败 (运行不足 10s 就崩) 时打印告警, 便于定位"配置错了"而不是"偶发崩溃"

用法:
  python shared/supervise.py --dir llm --script free_llm_gateway.py
"""

import argparse
import os
import subprocess
import sys
import time

BACKOFF = (3, 5, 10, 30, 60)
MIN_UPTIME = 10.0


def _stop_requested(stop_file):
    return os.path.exists(stop_file)


def _clear_stop(stop_file):
    try:
        os.remove(stop_file)
    except Exception:
        pass


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dir", required=True, help="网关目录 (相对项目根或绝对路径)")
    ap.add_argument("--script", required=True, help="要守护的入口脚本")
    ap.add_argument("--stop-name", default=".stop-gateway")
    ap.add_argument("--python", default=None)
    args = ap.parse_args()

    gw_dir = args.dir if os.path.isabs(args.dir) else os.path.abspath(args.dir)
    script = args.script if os.path.isabs(args.script) else os.path.join(gw_dir, args.script)
    stop_file = os.path.join(gw_dir, args.stop_name)
    py = args.python or sys.executable or "python"

    if not os.path.exists(script):
        print("[supervise] 找不到脚本 %s" % script, flush=True)
        return 2

    print("[supervise] 守护 %s (python=%s)" % (script, py), flush=True)
    fail_streak = 0

    while True:
        if _stop_requested(stop_file):
            _clear_stop(stop_file)
            print("[supervise] 收到停止请求, 退出", flush=True)
            return 0

        t0 = time.time()
        print("[supervise] 启动子进程 ...", flush=True)
        try:
            child = subprocess.Popen([py, script], cwd=gw_dir)
        except Exception as e:
            print("[supervise] 启动失败: %r" % (e,), flush=True)
            return 2

        while True:
            rc = child.poll()
            if rc is not None:
                break
            if _stop_requested(stop_file):
                _clear_stop(stop_file)
                print("[supervise] 收到停止请求, 结束子进程", flush=True)
                try:
                    child.terminate()
                except Exception:
                    pass
                try:
                    child.wait(timeout=10)
                except Exception:
                    try:
                        child.kill()
                    except Exception:
                        pass
                return 0
            time.sleep(0.5)

        uptime = time.time() - t0
        if rc == 0:
            print("[supervise] 子进程正常退出 (code 0), 不再重启", flush=True)
            return 0

        if uptime < MIN_UPTIME:
            fail_streak += 1
            print("[supervise] 注意: 子进程 %.1fs 就退出 (code %s), 连续第 %d 次 —— "
                  "持续如此通常是配置/端口问题, 不是偶发崩溃" % (uptime, rc, fail_streak),
                  flush=True)
        else:
            fail_streak = 0

        delay = BACKOFF[min(fail_streak, len(BACKOFF) - 1)]
        print("[supervise] 子进程退出 (code %s), %ds 后重启" % (rc, delay), flush=True)
        # 退避期间也要能被停止请求打断
        waited = 0.0
        while waited < delay:
            if _stop_requested(stop_file):
                _clear_stop(stop_file)
                print("[supervise] 退避中收到停止请求, 退出", flush=True)
                return 0
            time.sleep(0.5)
            waited += 0.5


if __name__ == "__main__":
    sys.exit(main())