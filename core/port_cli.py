# -*- coding: utf-8 -*-
"""
core/port_cli.py -- 端口解析命令行入口 (给 .bat / PowerShell 用)

用法::

    python core/port_cli.py llm            -> 8797
    python core/port_cli.py all            -> llm=8797 image=8798 video=8799 panel=8897
    python core/port_cli.py llm --env      -> set EG_LLM_PORT=8797  (bat 可直接 call/eval)

优先级与 Python 侧完全一致:
    环境变量 EG_<COMP>_PORT > config/enhanced-config.json > 内置默认

这样 bat / 监控脚本 / 各网关服务端永远拿到同一个端口, 改一处配置全局生效。
"""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from core.config import cfg  # noqa: E402

COMPONENTS = ("llm", "image", "video", "tts", "panel")


def main():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    comp = args[0] if args else "all"
    env_mode = "--env" in sys.argv
    c = cfg()

    if comp == "all":
        if env_mode:
            for k in COMPONENTS:
                print("set EG_%s_PORT=%d" % (k.upper(), c.resolve_port(k)))
        else:
            print(" ".join("%s=%d" % (k, c.resolve_port(k)) for k in COMPONENTS))
        return

    if comp not in COMPONENTS:
        print("unknown component: %s (choose from %s)" %
              (comp, ",".join(COMPONENTS)), file=sys.stderr)
        raise SystemExit(2)

    p = c.resolve_port(comp)
    if env_mode:
        print("set EG_%s_PORT=%d" % (comp.upper(), p))
    else:
        print(p)


if __name__ == "__main__":
    main()
