# -*- coding: utf-8 -*-
"""
core/harnesses/launch.py -- Harness 启动器 (把适配层从"库"变成"钩子")

职责: 把一个 AI 客户端进程(Claude Code / Codex / Cline ...)接到本网关。
流程: 解析参数 -> apply() 注入环境变量 -> 启动客户端子进程 -> 退出后 restore()。

默认零副作用:
  * 不 import 本模块以外的东西不生效; 不调用 main() 不注入任何环境变量。
  * --dry-run 只打印将要注入的键名(不打印 token 值)与命令, 不启动进程。
  * 客户端结束后无论成功失败都 restore(), 不污染父 shell 环境。

用法(由 start-*.bat 调用, 也可手动):
  python -m core.harnesses.launch claude-code -- <客户端命令...>
  python -m core.harnesses.launch codex --base-url http://127.0.0.1:8797/v1 -- codex
  python -m core.harnesses.launch cline --dry-run -- echo hi

端口来源(优先级): --base-url > EG_LLM_PORT 环境变量 > config/enhanced-config.json > 8797
token 来源(优先级): --token > GW_INBOUND_KEY 环境变量 > "eg-local" (入站鉴权默认关, 占位即可)
"""
import argparse
import os
import subprocess
import sys

from . import apply as env_apply, restore as env_restore, registry


def _default_base_url():
    """按 <协议> 构造本网关地址。仅 llm 网关承栽 anthropic/responses。"""
    port = os.environ.get("EG_LLM_PORT", "").strip()
    if not port:
        try:
            from ..config import resolve_port
            port = str(resolve_port("llm"))
        except Exception:
            port = "8797"
    return "http://127.0.0.1:%s/v1" % port


def _resolve_token(cli_token):
    if cli_token:
        return cli_token
    return os.environ.get("GW_INBOUND_KEY", "") or "eg-local"


def build_parser():
    p = argparse.ArgumentParser(
        prog="python -m core.harnesses.launch",
        description="用一个 AI 客户端适配器的环境变量启动客户端, 结束后还原。")
    p.add_argument("harness", choices=sorted(registry()),
                   help="客户端名称: %s" % ", ".join(sorted(registry())))
    p.add_argument("--base-url", default=None,
                   help="网关地址(默认自动: http://127.0.0.1:<EG_LLM_PORT>/v1)")
    p.add_argument("--token", default=None,
                   help="注入的 API token(默认 GW_INBOUND_KEY 或 eg-local 占位)")
    p.add_argument("--dry-run", action="store_true",
                   help="只显示将要注入的键名与命令, 不启动进程")
    return p


def main(argv=None):
    # 手动按 "--" 分离: 之前是 launcher 参数, 之后是客户端命令。
    # 不用 argparse.REMAINDER, 否则它会把 --dry-run 等选项也吞进命令。
    argv = list(sys.argv[1:] if argv is None else argv)
    if "--" in argv:
        sep = argv.index("--")
        opt_args, cmd = argv[:sep], argv[sep + 1:]
    else:
        opt_args, cmd = argv, []
    args = build_parser().parse_args(opt_args)
    if not cmd:
        print("[harness-launch] 错误: 缺少客户端命令 (用 -- 分隔)", file=sys.stderr)
        print("  例: python -m core.harnesses.launch claude-code -- claude", file=sys.stderr)
        return 2

    base_url = args.base_url or _default_base_url()
    token = _resolve_token(args.token)
    adapter = registry()[args.harness]

    if args.dry_run:
        env = adapter.build_env(base_url, token)
        print("[harness-launch] dry-run, 不启动进程")
        print("  harness   : %s (协议 %s)" % (adapter.name, adapter.protocol))
        print("  base_url  : %s" % base_url)
        print("  注入键名  : %s" % ", ".join(sorted(env)))
        print("  (token 值已隐藏)")
        print("  命令      : %s" % " ".join(cmd))
        return 0

    snapshot = env_apply(args.harness, base_url, token)
    try:
        print("[harness-launch] 启动 %s -> %s (协议 %s)" %
              (args.harness, base_url, adapter.protocol))
        # P4: Windows 下 .bat/.cmd 不能 shell=False 直接执行 (WinError 193
        # "不是有效的 Win32 应用程序"), 必须经 cmd /c。其它可执行文件保持 shell=False。
        run_cmd = cmd
        use_shell = False
        if os.name == "nt" and cmd and cmd[0].lower().endswith((".bat", ".cmd")):
            run_cmd = ["cmd", "/c"] + cmd
        return subprocess.call(run_cmd, shell=use_shell)
    except FileNotFoundError:
        print("[harness-launch] 找不到客户端命令: %s" % cmd[0], file=sys.stderr)
        return 127
    except PermissionError:
        print("[harness-launch] 无权限执行: %s" % cmd[0], file=sys.stderr)
        return 126
    except OSError as e:
        # 覆盖 WinError 193 等: shell=False 执行了非 PE 文件
        print("[harness-launch] 启动失败: %s" % e, file=sys.stderr)
        return 126
    except KeyboardInterrupt:
        return 130
    finally:
        env_restore(snapshot)
        print("[harness-launch] 环境变量已还原, 父进程未受影响。")


if __name__ == "__main__":
    sys.exit(main())
