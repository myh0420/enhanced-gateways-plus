# -*- coding: utf-8 -*-
"""
control-panel/server.py -- 网关统一控制面板

功能:
  * 聚合四个网关 (llm/image/video/tts, 端口由 core.config 动态解析) 的 /status 与 /activity,
    给前端提供「运行中任务 + 每一步过程 + 历史记录」的统一视图.
  * 读取跨网关共享的 novai-daily.json 显示每日免费额度进度.
  * 提供 start/stop/restart 接口, 复用各网关自带的 start-*.bat (带崩溃自重启).

依赖: 仅 Python 标准库. 端口由 config/enhanced-config.json 配置.
"""
import os
import sys
import json
import time
import socket
import subprocess
import urllib.request
import urllib.error
import urllib.parse
import re
import io
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE = os.path.dirname(os.path.abspath(__file__))          # control-panel/
GATEWAYS_DIR = os.path.dirname(BASE)                       # gateways/
SHARED_DIR = os.path.join(GATEWAYS_DIR, "shared")
if SHARED_DIR not in sys.path:
    sys.path.insert(0, SHARED_DIR)
import crypto_dpapi          # noqa: E402  DPAPI 加密 (API Key 不落明文)
import gw_core               # noqa: E402  配置原子保存 / 缩写工具

# ---- Enhanced Gateways 分层骨架: 统一端口解析 / 路由注册表 (Registry) ----
if GATEWAYS_DIR not in sys.path:
    sys.path.insert(0, GATEWAYS_DIR)
import core as EG
from core.router import Router

NOVAI_QUOTA_FILE = os.path.join(SHARED_DIR, "novai-daily.json")
NOVAI_LIMITS = {"text_image": 10, "video": 5, "freetheai": 50}


def _p(component):
    """端口统一走 core.config (环境变量 > enhanced-config.json > 默认)。"""
    return EG.cfg().resolve_port(component)


# ---- P4 面板安全加固 (默认全关, 零副作用; 仅暴露到局域网/反代时才开) ----
def _security():
    """读取 security 配置段; 缺字段时用安全默认值。"""
    s = EG.cfg().section("security", {})
    return {
        "auth_enabled": bool((s.get("auth") or {}).get("enabled", False)),
        "cors_allow_all": bool(s.get("cors_allow_all", False)),
        "reveal_plaintext": bool(s.get("reveal_plaintext", False)),
    }


def _auth_ok(h):
    """鉴权: security.auth.enabled=true 时, 写操作必须带匹配的 X-Panel-Token。
    token 取环境变量 EG_PANEL_TOKEN; 未设置则一律拒绝 (确定性失败, 不放空门)。"""
    if not _security()["auth_enabled"]:
        return True
    expect = os.environ.get("EG_PANEL_TOKEN", "")
    got = h.headers.get("X-Panel-Token", "")
    return bool(expect) and got == expect


def _cors_origin():
    return "*" if _security()["cors_allow_all"] else None


def _mask(value):
    """reveal 默认打码: 只留前4后4, 中间星号; 短值全遮。"""
    v = str(value or "")
    if len(v) <= 8:
        return "*" * len(v)
    return v[:4] + "*" * (len(v) - 8) + v[-4:]


def _reveal_value(value):
    """按 security.reveal_plaintext 决定返回明文还是打码。"""
    return value if _security()["reveal_plaintext"] else _mask(value)


GATEWAYS = [
    {"name": "llm", "label": "LLM 文本网关", "port": _p("llm"), "dir": "llm",
     "script": "free_llm_gateway.py", "log": "gateway.log", "supervise": True,
     "title": "LLM-Gateway-%d" % _p("llm"), "status": "/status", "activity": "/activity"},
    {"name": "image", "label": "图片网关", "port": _p("image"), "dir": "image",
     "script": "image-gateway.py", "log": "gateway.log",
     "title": "Image-Gateway-%d" % _p("image"), "status": "/status", "activity": "/activity"},
    {"name": "video", "label": "视频网关", "port": _p("video"), "dir": "video",
     "script": "video-gateway.py", "log": "gateway.log",
     "title": "Video-Gateway-%d" % _p("video"), "status": "/status", "activity": "/activity"},
    {"name": "tts", "label": "TTS 语音网关", "port": _p("tts"), "dir": "tts",
     "script": "tts-gateway.py", "log": "logs/tts-gateway.log",
     "title": "TTS-Gateway-%d" % _p("tts"), "status": "/status", "activity": "/activity"},
]
GW_BY_NAME = {g["name"]: g for g in GATEWAYS}

# ---- 桌面端程序监控 (已停用 / disabled) ----
# 早期曾误解为「在页面里监控 OmniStudio 桌面端程序」;
# 用户真实需求是「把监控面板本身以桌面窗口形式运行」(见 monitor_desktop.bat),
# 故此处置空: 相关函数仍保留, 但在 DESKTOP_APPS=[] 下不会被调用/激活。
DESKTOP_APPS = []
DESKTOP_BY_NAME = {}

# 绕过本机 http_proxy, 否则本地请求会走代理返 502
# 注意: Python 3.13 的 urlopen 不接受 proxies= 参数, 必须自建 opener.
_NO_PROXY_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _fetch(url, timeout=4):
    try:
        req = urllib.request.Request(url, headers={"Accept": "application/json"})
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "replace"))
    except Exception as e:
        return None, {"error": str(e)}


def _check_listening(port, timeout=0.3):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.settimeout(timeout)
    try:
        return s.connect_ex(("127.0.0.1", port)) == 0
    except Exception:
        return False
    finally:
        try:
            s.close()
        except Exception:
            pass


def get_overview():
    out = {"ts": time.time(), "gateways": [], "quota": None, "desktop": []}
    for g in GATEWAYS:
        entry = {"name": g["name"], "label": g["label"], "port": g["port"],
                 "listening": _check_listening(g["port"]),
                 "status": None, "activity": None}
        if entry["listening"]:
            st, status = _fetch("http://127.0.0.1:%d%s" % (g["port"], g["status"]))
            if st == 200:
                entry["status"] = status
            ac, activity = _fetch("http://127.0.0.1:%d%s" % (g["port"], g["activity"]))
            if ac == 200:
                entry["activity"] = activity
        out["gateways"].append(entry)
    for a in DESKTOP_APPS:
        try:
            out["desktop"].append(desktop_status(a))
        except Exception as e:
            out["desktop"].append({"name": a["name"], "label": a["label"],
                                  "port": a["port"], "listening": False,
                                  "running": False, "error": str(e)})
    try:
        with open(NOVAI_QUOTA_FILE, "r", encoding="utf-8") as f:
            q = json.load(f)
        today = time.strftime("%Y-%m-%d", time.localtime())
        if q.get("day") != today:
            q = {"day": today, "text_image": 0, "video": 0, "freetheai": 0}
        out["quota"] = {
            "day": today,
            "buckets": {b: {"used": q.get(b, 0), "limit": NOVAI_LIMITS[b]}
                        for b in NOVAI_LIMITS},
        }
    except Exception as e:
        out["quota"] = {"error": str(e)}
    return out


# 各网关配置文件名: 用于读取 log_path, 解析网关真实日志位置
_GW_CONFIG_FILE = {"llm": "gateway-config.json", "image": "image-config.json", "video": "video-config.json", "tts": "tts-config.json"}


def _gateway_log_path(g):
    """返回网关真实日志文件的绝对路径。

    网关自身 logging 按各 config 的 log_path 写到 logs/ 子目录
    (如 logs/image-gateway.log、logs/video-gateway.log), 而面板旧逻辑只读
    顶层 gateway.log, 导致 image/video 在面板里看不到日志。
    这里优先读 config.log_path, 兜底旧约定 g['log'](顶层 gateway.log,
    面板拉起网关时的 stdout 捕获文件, 与网关 FileHandler 文件分离, 避免 Windows 文件互斥)。
    """
    d = os.path.join(GATEWAYS_DIR, g["dir"])
    cfg_file = _GW_CONFIG_FILE.get(g.get("name"))
    if cfg_file:
        try:
            with open(os.path.join(d, cfg_file), encoding="utf-8") as f:
                lp = json.load(f).get("log_path")
            if lp:
                p = os.path.normpath(os.path.join(d, lp))
                if os.path.exists(p):
                    return p
        except Exception:
            pass
    legacy = os.path.normpath(os.path.join(d, g["log"]))
    if os.path.exists(legacy):
        return legacy
    # 都不存在时返回 config 推导路径, 便于前端提示文件缺失
    if cfg_file:
        try:
            with open(os.path.join(d, cfg_file), encoding="utf-8") as f:
                lp = json.load(f).get("log_path")
            if lp:
                return os.path.normpath(os.path.join(d, lp))
        except Exception:
            pass
    return legacy


def tail_log(g, lines=200):
    path = _gateway_log_path(g)
    if not os.path.exists(path):
        return []
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as f:
            data = f.readlines()
        return [l.rstrip("\n") for l in data[-lines:]]
    except Exception as e:
        return [str(e)]


def _run(cmd):
    """执行系统命令, 返回 (returncode, stdout_str).
    中文 Windows 下 netstat/tasklist 输出为 GBK, 故按字节读取后显式解码。"""
    try:
        r = subprocess.run(cmd, capture_output=True, timeout=20)
        out = (r.stdout or b"").decode("gbk", "replace")
        return r.returncode, out
    except Exception as e:
        return -1, str(e)


def _find_listening_pid(port):
    rc, out = _run(["netstat", "-ano"])
    if rc != 0:
        return None
    for line in out.splitlines():
        if (":%d" % port) in line and "LISTENING" in line:
            parts = line.split()
            try:
                return int(parts[-1])
            except Exception:
                return None
    return None


def _parent_pid(pid):
    """best-effort: 用 wmic 取父进程 (新版 Windows 可能无 wmic, 失败返回 None)。"""
    if not pid:
        return None
    rc, out = _run(["wmic", "process", "where", "ProcessId=%s" % pid,
                    "get", "ParentProcessId"])
    if rc != 0:
        return None
    for line in out.splitlines():
        line = line.strip()
        if line.isdigit() and int(line) != pid:
            return int(line)
    return None


def _kill(pid):
    if pid:
        _run(["taskkill", "/f", "/t", "/pid", str(pid)])


def _pid_cmdline(pid):
    """best-effort 取进程命令行 (wmic 在新版 Windows 已移除, 优先用 CIM)。"""
    if not pid:
        return ""
    rc, out = _run(["powershell", "-NoProfile", "-Command",
                    "(Get-CimInstance Win32_Process -Filter 'ProcessId=%d').CommandLine"
                    % int(pid)])
    return " ".join((out or "").split()).lower() if rc == 0 else ""


def _pid_looks_like(g, pid):
    """这个 PID 是不是本网关自己的进程?

    PID 会被复用, 旧 Pid 文件 (或 netstat 读到的父进程) 可能早已指向别人的进程。
    直接 taskkill 会误杀, 所以杀之前要求命令行里能看到网关目录或脚本名。
    """
    line = _pid_cmdline(pid)
    if not line:
        return False
    marker_dir = os.path.join(GATEWAYS_DIR, g["dir"]).replace("\\", "/").lower()
    return (marker_dir in line.replace("\\", "/")
            or g["script"].lower() in line)


def _pids_by_title(title):
    """返回窗口标题精确匹配 title 的进程 PID 列表 (覆盖经 bat 启动、带自重启循环的实例)。"""
    if not title:
        return []
    rc, out = _run(["tasklist", "/v", "/fi", "WINDOWTITLE eq %s" % title])
    pids = []
    for line in out.splitlines():
        cols = line.split()
        if len(cols) >= 2 and cols[1].isdigit():
            img = cols[0].lower()
            if img in ("cmd.exe", "python.exe", "pythonw.exe", "py.exe"):
                pids.append(int(cols[1]))
    return pids


def _pid_alive(pid):
    if not pid:
        return False
    rc, out = _run(["tasklist", "/fi", "PID eq %d" % pid])
    return ("%d" % pid) in out.replace(" ", "")


RUN_DIR = os.path.join(BASE, ".run")


def _pidfile(g):
    return os.path.join(RUN_DIR, "%s.pid" % g["name"])


def _write_pidfile(g, pid):
    try:
        os.makedirs(RUN_DIR, exist_ok=True)
        with open(_pidfile(g), "w") as f:
            f.write(str(pid))
    except Exception:
        pass


def _read_pidfile(g):
    """读 PID 文件; 里面记的进程已经不在就直接返回 None 并清掉文件。

    旧文件可能停留在几周前的 PID 上 (例如网关是用 bat / 守护进程拉起的, 面板从未
    写过它), 而 PID 又会被复用 —— 留着只会在 Stop 时误杀别人。
    """
    try:
        with open(_pidfile(g), "r") as f:
            pid = int((f.read() or "").strip() or 0)
    except Exception:
        return None
    if not pid or not _pid_alive(pid):
        _remove_pidfile(g)
        return None
    return pid


def _remove_pidfile(g):
    try:
        os.remove(_pidfile(g))
    except Exception:
        pass


# 网关启动后端口就绪的等待上限 (秒). LLM 网关冷启动需加载 12 组/~400 模型并解密
# 多个密钥, 端口就绪通常只需数秒, 但留足余量避免误报 "进程已启动但端口未监听".
START_WAIT_TIMEOUT = 60


def start_gateway(g):
    """控制面板直接拉起网关 (不经重启循环 bat), 用 PID 文件跟踪。
    网关脚本启动时会自动读取 ../shared/env.local.bat 注入密钥, 无需面板再注入。"""
    # 清掉上一次停止留下的哨兵, 避免被误判为"要求停止"
    try:
        os.remove(os.path.join(GATEWAYS_DIR, g["dir"], ".stop-gateway"))
    except Exception:
        pass
    if _check_listening(g["port"]):
        return {"ok": True, "already": True,
                "msg": "端口 %d 已在监听 (可能由其他启动方式拉起, 面板可接管停止)" % g["port"]}
    py = sys.executable or "python"
    script = os.path.join(GATEWAYS_DIR, g["dir"], g["script"])
    if not os.path.exists(script):
        return {"ok": False, "error": "找不到脚本 %s" % script}
    log_path = os.path.join(GATEWAYS_DIR, g["dir"], g["log"])
    env = dict(os.environ)
    # 强制 UTF-8 日志: 面板直接拉起时 stdout 重定向到文件, 控制台 locale 可能是
    # GBK/CP1252, 导致网关中文日志乱码。设置 PYTHONUTF8=1 让 Python 全链路 UTF-8。
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    try:
        # 启动前先跑 auto_discover: 探测免key免注册免费源, 自动建/更新组并写回本网关配置.
        # 这样无论双击 bat 还是面板启动, 都会自动把白名单里的免费 provider 加成组.
        _ad_py = os.path.join(GATEWAYS_DIR, "shared", "auto_discover.py")
        _gw_dir = os.path.join(GATEWAYS_DIR, g["dir"])
        if os.path.exists(_ad_py):
            try:
                subprocess.run([py, _ad_py, "--gateway", _gw_dir],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=90)
            except Exception:
                pass
        logf = open(log_path, "ab", buffering=0)
        # 标记 supervise 的网关交给守护进程拉起: 进程崩了会被自动重启,
        # 否则就是"裸进程", 崩一次就永久离线 (8797 之前就是这个状态)。
        if g.get("supervise"):
            _sv = os.path.join(GATEWAYS_DIR, "shared", "supervise.py")
            if os.path.exists(_sv):
                argv = [py, _sv, "--dir", os.path.join(GATEWAYS_DIR, g["dir"]),
                        "--script", g["script"]]
            else:
                argv = [py, script]
        else:
            argv = [py, script]
        p = subprocess.Popen(
            argv,
            cwd=os.path.join(GATEWAYS_DIR, g["dir"]),
            stdout=logf, stderr=logf,
            env=env,
            close_fds=True,
            creationflags=0x00000008 | 0x00000200,  # DETACHED | NEW_PROCESS_GROUP
        )
        _write_pidfile(g, p.pid)
        # 轮询等待端口就绪: 每 1 秒检查一次, 最多 START_WAIT_TIMEOUT 秒.
        # 同时检测进程是否提前退出 —— 真崩溃应立刻报错并附日志尾部, 而非傻等超时.
        waited = 0
        while waited < START_WAIT_TIMEOUT:
            if _check_listening(g["port"]):
                return {"ok": True, "pid": p.pid, "msg": "已启动 (PID %d)" % p.pid}
            rc = p.poll()
            if rc is not None:
                tail = tail_log(g, 25)
                return {"ok": False, "pid": p.pid,
                        "error": "进程 (PID %d) 已退出, 退出码 %s, 启动失败. 见日志 %s"
                                 % (p.pid, rc, log_path),
                        "log_tail": tail}
            time.sleep(1)
            waited += 1
        # 超过等待上限仍无端口: 可能进程还在跑但端口迟迟不就绪
        rc = p.poll()
        if rc is not None:
            tail = tail_log(g, 25)
            return {"ok": False, "pid": p.pid,
                    "error": "进程 (PID %d) 已退出, 退出码 %s, 启动失败. 见日志 %s"
                             % (p.pid, rc, log_path),
                    "log_tail": tail}
        _remove_pidfile(g)
        return {"ok": False, "pid": p.pid,
                "error": "进程已启动但端口 %d 在 %d 秒内未监听, 见日志 %s"
                         % (g["port"], START_WAIT_TIMEOUT, log_path)}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def stop_gateway(g):
    """停止网关: 先请它平滑停机(停止领新任务, 等在飞的下载落盘), 不行再硬杀。

    2026-12-08: 面板原来直接 taskkill /f, 正在下载的成片当场被杀, 任务停在
    processing。视频网关现在有 POST /admin/shutdown, 会 drain 完再自己退出;
    没有该端点的网关(LLM/图片/TTS)会立刻连接失败, 原逻辑不变。
    """
    killed = []
    skipped = []
    seen = set()

    def _kill_once(pid):
        if pid and str(pid) not in seen:
            _kill(pid)
            seen.add(str(pid))
            killed.append(str(pid))

    # 0) 先写哨兵文件: 任何经 start-*.bat 启动的实例检测到后即退出, 不再重启
    stop_file = os.path.join(GATEWAYS_DIR, g["dir"], ".stop-gateway")
    try:
        open(stop_file, "w").close()
    except Exception:
        pass

    # 0.5) 平滑停机优先
    graceful = False
    try:
        _req = urllib.request.Request(
            "http://127.0.0.1:%d/admin/shutdown" % g["port"],
            data=json.dumps({"drain_sec": 45}).encode("utf-8"),
            method="POST", headers={"Content-Type": "application/json"})
        with urllib.request.urlopen(_req, timeout=8) as _r:
            _j = json.loads(_r.read().decode("utf-8") or "{}")
        if _j.get("ok"):
            graceful = True
            _drain = float(_j.get("drain_sec") or 45)
            _end = time.time() + _drain + 20
            while time.time() < _end and _check_listening(g["port"]):
                time.sleep(0.5)
            if not _check_listening(g["port"]):
                _remove_pidfile(g)
                try:
                    os.remove(stop_file)
                except Exception:
                    pass
                return {"ok": True, "killed": [], "skipped": [], "title": g["title"],
                        "stopped": True, "still_listening": False, "graceful": True}
    except Exception:
        pass    # 没有该端点 / 已停 / 连不上: 继续走硬杀

    # 1) 面板直接拉起的 PID 文件 (校验它真的是本网关进程, 防 PID 复用误杀)
    pf = _read_pidfile(g)
    if pf and _pid_looks_like(g, pf):
        _kill_once(pf)
    # 2) 窗口标题 (覆盖 启动所有网关.bat 等带重启循环的实例, 连 bat 窗口一起杀)
    for tpid in _pids_by_title(g["title"]):
        _kill_once(tpid)
    # 3) netstat 监听 PID + 其父进程树 (最后兜底)
    lpid = _find_listening_pid(g["port"])
    if lpid:
        # 只杀确认属于本网关的进程: 端口被别的程序占用时不能顺手把它杀掉,
        # 而是如实报出来, 由人判断。
        if _pid_looks_like(g, lpid):
            _kill_once(lpid)
            # 父进程只在确认也是本网关时杀 (守护进程 supervise.py 的命令行里也有网关目录)
            ppid_ = _parent_pid(lpid)
            if ppid_ and _pid_looks_like(g, ppid_):
                _kill_once(ppid_)
        else:
            skipped.append({"pid": lpid, "reason": "占用端口但命令行不是本网关"})
    _remove_pidfile(g)
    time.sleep(1.5)
    # 清掉哨兵, 避免下次 start 误判
    try:
        os.remove(stop_file)
    except Exception:
        pass
    still = _check_listening(g["port"])
    stopped = not still
    return {"ok": stopped, "killed": killed, "skipped": skipped, "title": g["title"],
            "stopped": stopped, "still_listening": still, "graceful": graceful}


def restart_gateway(g):
    r = stop_gateway(g)
    time.sleep(1)
    s = start_gateway(g)
    ok = bool(r.get("ok")) and bool(s.get("ok"))
    msg = ""
    if not r.get("ok"):
        msg = "stop 阶段未完全停止: " + str(r.get("still_listening"))
    elif not s.get("ok"):
        msg = "start 阶段: " + str(s.get("error") or s.get("msg"))
    return {"ok": ok, "stop": r, "start": s, "msg": msg}


# ---------------------------------------------------------------- 模型/模型组自管理
# 让用户在控制面板里自助「添加模型 / 添加模型组 / 停用劣质模型 / 删除模型」,
# 不再需要改配置文件 (改动会原子落盘并自动重启对应网关生效)。
CONFIG_FILES = {
    "image": os.path.join(GATEWAYS_DIR, "image", "image-config.json"),
    "video": os.path.join(GATEWAYS_DIR, "video", "video-config.json"),
    "llm": os.path.join(GATEWAYS_DIR, "llm", "gateway-config.json"),
    # TTS 的结构是 sources (引擎链), 不是 groups; 读写都由下面的适配层处理
    "tts": os.path.join(GATEWAYS_DIR, "tts", "tts-config.json"),
}


def _load_cfg(gw):
    p = CONFIG_FILES.get(gw)
    if not p or not os.path.exists(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception as e:
        return {"_load_error": str(e)}


def _save_cfg(gw, cfg):
    p = CONFIG_FILES[gw]
    gw_core.save_cfg_atomic(p, cfg, backup=True, max_backups=5)


def _cred_value(raw):
    """把 UI 传入的 key 归一成可存储形式:
      - 留空           -> ""  (免密钥通道)
      - env:XXX        -> 原样 (走环境变量)
      - ENC[...]       -> 原样 (已是密文)
      - 其它明文        -> DPAPI 加密成 ENC[...]  (绝不落明文)
    加密失败(非 Windows/库缺失)直接抛错, 不降级成明文 —— 安全优先。"""
    v = (raw or "").strip()
    if not v:
        return ""
    if v.startswith("env:") or v.startswith("ENC["):
        return v
    return crypto_dpapi.encrypt(v)


# ---------------------------------------------------------------- TTS 适配层
# TTS 的配置是 sources (有序引擎链)，不是 groups。下面把「模型组 / 模型 / 凭证」
# 这套通用语义完整翻译成 sources 字段，使「模型管理」Tab 的四个网关能力一致。
TTS_TYPES = ("openai", "unrealspeech", "edge-tts")
TTS_ENV_FILE = os.path.join(SHARED_DIR, "env.local.bat")


def _tts_models(s, default_voice):
    """source 的可选 models 清单 -> 通用 members 视图。

    网关运行时只读 default_model / model_override；models 是面板维护的候选清单，
    由 _tts_sync_default() 保证两者始终一致，因此可以安全地增删/启停模型。
    """
    items = s.get("models")
    if not isinstance(items, list):
        mid = (s.get("model_override") or s.get("default_model")
               or (default_voice if s.get("type") == "edge-tts"
                   else (s.get("name") or "tts-1")))
        items = [{"model": mid, "abbr": "", "enabled": True, "order": 1}]
    out = []
    for i, m in enumerate(items, 1):
        if isinstance(m, str):
            m = {"model": m}
        out.append({"model": m.get("model") or "",
                    "abbr": m.get("abbr", ""),
                    "enabled": m.get("enabled") is not False,
                    "order": m.get("order", i)})
    return out


def _tts_sync_default(s):
    """models 变更后同步网关真正读取的 default_model / model_override。"""
    if s.get("type") == "edge-tts":
        return  # edge-tts 只用 voice，不读 model 字段
    items = s.get("models") or []
    active = [m for m in items if m.get("enabled") is not False and m.get("model")]
    pick = active[0]["model"] if active else ""
    if pick:
        s["default_model"] = pick
        if "model_override" in s:
            s["model_override"] = pick
    else:
        s.pop("default_model", None)
        s.pop("model_override", None)


def _tts_env_write(var, value):
    """把明文 key 写进 shared/env.local.bat（替换同名 set 行，否则追加）。

    TTS 网关的 _resolve_key 只读环境变量与该文件，不读配置里的密文，
    所以面板保存凭证必须落到这里才真正生效。绝不写进 tts-config.json。
    """
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", var or ""):
        return False, "环境变量名不合法（只允许字母/数字/下划线，且不以数字开头）"
    if not re.fullmatch(r"[A-Za-z0-9._+/\-=:]+", value or ""):
        return False, "密钥含 cmd 特殊字符（& | % ^ ! 引号等），请手动写入 shared/env.local.bat"
    if not os.path.exists(TTS_ENV_FILE):
        return False, "找不到 %s" % TTS_ENV_FILE
    try:
        with io.open(TTS_ENV_FILE, "r", encoding="utf-8", errors="ignore") as f:
            lines = f.read().splitlines()
        pat = re.compile(r"^\s*set\s+%s\s*=" % re.escape(var), re.I)
        newline = "set %s=%s" % (var, value)
        out, hit = [], False
        for ln in lines:
            if not hit and pat.match(ln):
                out.append(newline)
                hit = True
            else:
                out.append(ln)
        if not hit:
            out.append(newline)
        tmp = TTS_ENV_FILE + ".tmp"
        with io.open(tmp, "w", encoding="utf-8", newline="") as f:
            f.write("\r\n".join(out) + "\r\n")
        os.replace(tmp, TTS_ENV_FILE)
        return True, ""
    except Exception as e:
        return False, "写入 env.local.bat 失败: %s" % e


def tts_manage_view(cfg):
    """TTS -> 通用 groups 视图（结构与其他网关一致，另附 tts_* 扩展字段）。

    一个引擎源 = 一个模型组；default_model / models = 组内模型；
    api_key_env = 该组的凭证引用。状态优先取网关 /status.sources。
    """
    state_map = {}
    try:
        st, d = _fetch("http://127.0.0.1:%d/status" % _p("tts"))
        if st == 200 and isinstance(d, dict):
            for s in d.get("sources") or []:
                state_map[s.get("name")] = s
    except Exception:
        pass
    default_voice = cfg.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    srcs = cfg.get("sources") or []
    groups = []
    for i, s in enumerate(srcs, 1):
        name = s.get("name") or s.get("type") or ("source-%d" % i)
        typ = s.get("type") or ""
        enabled = s.get("enabled") is not False
        live = state_map.get(name) or {}
        state = live.get("state") or ("active" if enabled else "disabled")
        reason = live.get("reason") or ("已配置" if enabled else "enabled=false")
        key_spec = (s.get("api_key") or s.get("api_key_env") or "").strip()
        key_env = s.get("api_key_env") or ""
        if key_spec.startswith("ref:"):
            creds = [{"id": "main", "type": "ref",
                      "label": "凭证库: " + key_spec[4:],
                      "order": 0, "fallback": False}]
        elif key_spec.startswith("ENC["):
            creds = [{"id": "main", "type": "enc",
                      "label": "密钥(已加密) ●●●●",
                      "order": 0, "fallback": False}]
        elif key_spec.startswith("env:"):
            creds = [{"id": "main", "type": "env",
                      "label": "环境变量: " + key_spec[4:],
                      "order": 0, "fallback": False}]
        elif key_spec:
            creds = [{"id": "main", "type": "env",
                      "label": "环境变量: " + key_spec,
                      "order": 0, "fallback": False}]
        else:
            label = ("本地服务 / 内置引擎 · 免密钥"
                     if (s.get("base_url") or "").startswith(
                         ("http://127.0.0.1", "http://localhost"))
                     or typ == "edge-tts" else "免密钥")
            creds = [{"id": "main", "type": "none", "label": label,
                      "order": 0, "fallback": False}]
        groups.append({
            "name": name,
            "base_url": s.get("base_url") or "",
            "endpoint": "/v1/audio/speech",
            "kind": typ,
            "enabled": enabled,
            "members": _tts_models(s, default_voice),
            "credentials": creds,
            "tts_state": state,
            "tts_reason": reason,
            "tts_chain_index": live.get("chain_index"),
            "tts_order": i,
            "tts_count": len(srcs),
            "tts_type": typ,
            "tts_key_env": key_env,
            "tts_credential": key_spec,   # ref:/ENC/env:/变量名 (不含明文)
            "tts_omit_voice": bool(s.get("omit_voice")),
            "note": s.get("_note") or "",
        })
    return {"ok": True, "gw": "tts", "groups": groups}


def _do_manage_tts(body, cfg):
    """TTS 全部编辑动作：把通用 action 翻译成 sources 字段变更，并自动重启生效。"""
    action = body.get("action")
    srcs = cfg.setdefault("sources", [])
    name = (body.get("name") or body.get("group") or "").strip()
    default_voice = cfg.get("default_voice") or "zh-CN-XiaoxiaoNeural"

    def find_src(n):
        for s in srcs:
            if (s.get("name") or s.get("type")) == n:
                return s
        return None

    def skey(s, n):
        return (s.get("name") or s.get("type")) == n

    def commit(msg):
        return _commit("tts", cfg, msg)

    def new_source(n):
        typ = (body.get("kind") or body.get("type") or "openai").strip()
        if typ not in TTS_TYPES:
            raise ValueError("引擎类型只支持 openai / unrealspeech / edge-tts")
        base_url = (body.get("base_url") or "").strip()
        if typ != "edge-tts" and not base_url:
            raise ValueError("远端引擎必须提供 base_url")
        s = {"name": n, "type": typ}
        if base_url:
            s["base_url"] = base_url
        key = (body.get("api_key_env") or "").strip()
        raw_key = (body.get("api_key") or "").strip()
        if raw_key.startswith(("ref:", "ENC[", "env:")):
            # 新版: 凭证引用/密文/env: 统一写 api_key, 由网关 _resolve_key 解析
            s["api_key"] = raw_key
        elif raw_key and not key:
            # 裸 key 视为明文: 走 env.local.bat (见 upsert_credential), 这里只留变量名占位
            key = re.sub(r"[^A-Za-z0-9_]", "_", n).upper() + "_API_KEY"
        if key:
            s["api_key_env"] = key
        model = (body.get("default_model") or body.get("model") or "").strip()
        if model and typ != "edge-tts":
            s["default_model"] = model
        if bool(body.get("omit_voice")):
            s["omit_voice"] = True
        note = (body.get("note") or "").strip()
        if note:
            s["_note"] = note
        if body.get("enabled", True) is False:
            s["enabled"] = False
        return s

    try:
        if action == "add_group":
            if not name:
                return {"ok": False, "error": "引擎源名称不能为空"}
            if find_src(name):
                return {"ok": False, "error": "引擎源 %s 已存在" % name}
            s = new_source(name)
            if (body.get("position") or "").strip() == "head":
                srcs.insert(0, s)
            else:
                srcs.append(s)
            return commit("已添加 TTS 引擎源 %s（type=%s）" % (name, s["type"]))

        if action == "add_model":
            model = (body.get("model") or "").strip()
            if not model:
                return {"ok": False, "error": "模型名不能为空"}
            s = find_src(name)
            creating = s is None
            if creating:
                if not name:
                    return {"ok": False, "error": "目标引擎源不能为空"}
                s = new_source(name)
                srcs.append(s)
            items = _tts_models(s, default_voice)
            if any(m["model"] == model for m in items):
                return {"ok": False, "error": "引擎 %s 内已存在模型 %s" % (name, model)}
            abbr = gw_core.sanitize_abbr(body.get("abbr", ""))
            order = max([int(m.get("order", 0)) for m in items] + [0]) + 1
            items.append({"model": model, "abbr": abbr,
                          "enabled": True, "order": order})
            s["models"] = items
            _tts_sync_default(s)
            return commit("已添加模型 %s 到 %s%s"
                          % (model, name, "（并新建引擎源）" if creating else ""))

        if action == "remove_model":
            model = (body.get("model") or "").strip()
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            items = _tts_models(s, default_voice)
            left = [m for m in items if m["model"] != model]
            if len(left) == len(items):
                return {"ok": False, "error": "模型 %s 不存在" % model}
            s["models"] = left
            _tts_sync_default(s)
            return commit("已删除模型 %s" % model)

        if action in ("toggle_model", "update_model"):
            model = (body.get("model") or "").strip()
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            items = _tts_models(s, default_voice)
            hit = next((m for m in items if m["model"] == model), None)
            if hit is None:
                return {"ok": False, "error": "模型 %s 不存在" % model}
            if action == "toggle_model":
                hit["enabled"] = (bool(body["enabled"]) if "enabled" in body
                                  else not hit["enabled"])
            if "abbr" in body:
                ab = gw_core.sanitize_abbr(body.get("abbr", ""))
                if ab:
                    hit["abbr"] = ab
                else:
                    hit.pop("abbr", None)
            s["models"] = items
            _tts_sync_default(s)
            state = "启用" if hit["enabled"] else "停用"
            return commit("已%s模型 %s" % (state, model))

        if action == "toggle_group":
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            s["enabled"] = (s.get("enabled", True) is False)
            return commit("已%s TTS 引擎 %s"
                          % ("启用" if s["enabled"] else "停用", name))

        if action == "remove_group":
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            n_model = len(_tts_models(s, default_voice))
            cfg["sources"] = [x for x in srcs if not skey(x, name)]
            return commit("已删除 TTS 引擎源 %s（含 %d 个模型）" % (name, n_model))

        if action == "move_group":
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            idx = next((i for i, x in enumerate(srcs) if skey(x, name)), -1)
            direction = (body.get("direction") or "").strip()
            j = idx - 1 if direction == "up" else (idx + 1 if direction == "down" else -1)
            if j < 0 or j >= len(srcs):
                return {"ok": False, "error": "已在链首 / 链尾，或 direction 非法"}
            srcs[idx], srcs[j] = srcs[j], srcs[idx]
            return commit("已将 %s %s移一位（引擎链顺序即优先级）"
                          % (name, "上" if direction == "up" else "下"))

        if action == "reveal_credential":
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            spec = (s.get("api_key") or s.get("api_key_env") or "").strip()
            if not spec:
                return {"ok": True, "value": "(该引擎免密钥，无 API Key)"}
            try:
                val = crypto_dpapi.resolve_credential_value(spec)
            except Exception:
                val = None
            if val:
                return {"ok": True, "value": _reveal_value(val),
                        "masked": not _security()["reveal_plaintext"]}
            if spec.startswith(("ref:", "ENC[")):
                return {"ok": True, "value": "凭证 %s 未配置或解密失败，请在「凭证管理」绑定" % spec}
            return {"ok": True,
                    "value": "环境变量 %s 未设置，请在 shared/env.local.bat 填入" % spec}

        if action == "remove_credential":
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            if not (s.get("api_key") or s.get("api_key_env")):
                return {"ok": False, "error": "该引擎已是免密钥状态"}
            s.pop("api_key", None)
            s.pop("api_key_env", None)
            return commit("已移除 %s 的密钥引用（改为免密钥）" % name)

        if action == "upsert_credential":
            s = find_src(name)
            if not s:
                return {"ok": False, "error": "引擎源 %s 不存在" % name}
            raw = (body.get("cred_value") or body.get("api_key") or "").strip()
            if not raw:
                s.pop("api_key", None)
                s.pop("api_key_env", None)
                return commit("已把 %s 改为免密钥" % name)
            if raw.startswith("ref:"):
                # 集中凭证库槽位引用: 直接写 api_key, 网关走 crypto_dpapi 解密
                sid = raw[4:].strip()
                if not sid:
                    return {"ok": False, "error": "ref: 后面需要有槽位 id"}
                s.pop("api_key_env", None)
                s["api_key"] = "ref:" + sid
                return commit("已把 %s 的密钥指向凭证库槽位 %s（保存后自动重启生效）" % (name, sid))
            if raw.startswith("ENC["):
                # 配置内 DPAPI 密文, 由网关 _resolve_key 走 resolve_credential_value 解密
                s.pop("api_key_env", None)
                s["api_key"] = raw
                return commit("已把 %s 的密钥设为配置内密文（保存后自动重启生效）" % name)
            if raw.startswith("env:"):
                var = raw[4:].strip()
                if not var:
                    return {"ok": False, "error": "env: 后面需要有变量名"}
                s.pop("api_key", None)
                s["api_key_env"] = var
                return commit("已把 %s 的密钥指向环境变量 %s" % (name, var))
            # 明文：写入 shared/env.local.bat，config 里只留变量名
            var = s.get("api_key_env") or (
                re.sub(r"[^A-Za-z0-9_]", "_", name).upper() + "_API_KEY")
            ok, err = _tts_env_write(var, raw)
            if not ok:
                return {"ok": False, "error": err}
            s.pop("api_key", None)
            s["api_key_env"] = var
            return commit("已写入 %s 到 shared/env.local.bat 并绑定到 %s" % (var, name))

        return {"ok": False, "error": "未知操作: %s" % action}
    except ValueError as e:
        return {"ok": False, "error": str(e)}
    except Exception as e:
        return {"ok": False, "error": "执行失败: %s" % e}


# ---------------------------------------------------------------- 集中凭证管理
# 凭证存量: crypto_dpapi.cred_* 操作 shared/credentials.json; 各组配置只存 ref: 引用。
# 在这里改一次 -> 所有引用该槽位的组/网关同时生效 (重启后)。

def _cred_ref_usage():
    """反查: slot_id -> [ "网关:组#凭证id", ... ]。只读配置, 不解密。

    LLM/image/video 的凭证在 groups[].credentials[].value；
    TTS 的凭证在每个 source 的 api_key (ref:) 上, 需单独扫描 sources。
    """
    usage = {}
    for gw in ("llm", "image", "video"):
        cfg = _load_cfg(gw)
        if not isinstance(cfg, dict):
            continue
        for g in cfg.get("groups", []) or []:
            for c in g.get("credentials", []) or []:
                raw = str(c.get("value", "")) if isinstance(c, dict) else ""
                if raw.startswith("ref:"):
                    sid = raw[4:]
                    usage.setdefault(sid, []).append(
                        "%s:%s#%s" % (gw, g.get("name", "?"), c.get("id", "?")))
    # TTS: 一个引擎 source = 一个凭证引用 (api_key), 兼容旧 api_key_env 里的 ref:
    tts_cfg = _load_cfg("tts")
    if isinstance(tts_cfg, dict):
        for s in tts_cfg.get("sources", []) or []:
            if not isinstance(s, dict):
                continue
            raw = str(s.get("api_key") or s.get("api_key_env") or "")
            if raw.startswith("ref:"):
                sid = raw[4:]
                usage.setdefault(sid, []).append(
                    "tts:%s#main" % (s.get("name", "?"),))
    return usage


def _parse_ref_usage(ref):
    """把 'gw:group#credid' 解析成 (gw, group, credid); 失败返回 None。"""
    try:
        left, credid = ref.split("#", 1)
        gw, group = left.split(":", 1)
        if not (gw and group and credid):
            return None
        return gw, group, credid
    except (ValueError, TypeError):
        return None


def _group_cred_count(gw, group, exclude_credid):
    """统计 gw 网关 group 组里, 除 exclude_credid 外还剩几个凭证条目。
    返回 (剩余数, 总数); 组/配置不存在返回 (None, None)。"""
    if gw == "tts":
        return None, None  # tts 是 sources 结构, 单 source 单 key, 另行处理
    cfg = _load_cfg(gw)
    if not isinstance(cfg, dict) or cfg.get("_load_error"):
        return None, None
    for g in cfg.get("groups", []) or []:
        if g.get("name") == group:
            creds = [c for c in (g.get("credentials") or []) if isinstance(c, dict)]
            total = len(creds)
            # 只数启用中的凭证: 禁用的 key 不能立即补位
            rest = [c for c in creds
                    if c.get("id") != exclude_credid and c.get("enabled", True)]
            return len(rest), total
    return None, None


def _unbind_one_ref(gw, group, credid):
    """从 gw:group 移除一条凭证引用 (credid)。返回 (ok, msg)。不重启, 由调用方统一处理。"""
    try:
        if gw == "tts":
            cfg = _load_cfg("tts")
            if not isinstance(cfg, dict):
                return False, "tts 配置读取失败"
            for s in cfg.get("sources", []) or []:
                if isinstance(s, dict) and s.get("name") == group:
                    s.pop("api_key", None)
                    s.pop("api_key_env", None)
                    _save_cfg("tts", cfg)
                    return True, "已把 tts 引擎源 %s 改为免密钥" % group
            return False, "tts 引擎源 %s 不存在" % group
        cfg = _load_cfg(gw)
        if not isinstance(cfg, dict):
            return False, "%s 配置读取失败" % gw
        for g in cfg.get("groups", []) or []:
            if g.get("name") == group:
                creds = g.get("credentials") or []
                new = [c for c in creds if c.get("id") != credid]
                if len(new) == len(creds):
                    return False, "组 %s 中找不到凭证 %s" % (group, credid)
                g["credentials"] = new
                _save_cfg(gw, cfg)
                return True, "已从 %s:%s 移除凭证 %s" % (gw, group, credid)
        return False, "组 %s 不存在" % group
    except Exception as e:
        return False, "解绑失败: %s" % e


def _bind_ref_targets():
    """列出可绑定的目标: {gw: [组名/引擎源名, ...]}。"""
    out = {}
    for gw in ("llm", "image", "video"):
        cfg = _load_cfg(gw)
        names = []
        if isinstance(cfg, dict) and not cfg.get("_load_error"):
            names = [g.get("name") for g in (cfg.get("groups") or [])
                     if isinstance(g, dict) and g.get("name")]
        out[gw] = names
    tts_cfg = _load_cfg("tts")
    tts_names = []
    if isinstance(tts_cfg, dict) and not tts_cfg.get("_load_error"):
        tts_names = [s.get("name") for s in (tts_cfg.get("sources") or [])
                     if isinstance(s, dict) and s.get("name")]
    out["tts"] = tts_names
    return out


def credentials_view():
    """凭证管理页数据: 全部槽位 + 每个槽位被哪些组引用 (不含明文)。"""
    try:
        items = crypto_dpapi.cred_list()
    except Exception as e:
        return {"ok": False, "error": "读取凭证库失败: %s" % e}
    usage = _cred_ref_usage()
    for it in items:
        it["used_by"] = usage.get(it["id"], [])
    # 统计
    return {
        "ok": True,
        "store_path": "shared/credentials.json",
        "count": len(items),
        "ref_count": sum(len(v) for v in usage.values()),
        "unused": [it["id"] for it in items if not it["used_by"]],
        "credentials": items,
        "targets": _bind_ref_targets(),
    }


def _restart_cred_consumers():
    """重启引用了凭证库的所有网关 (llm/image/video/tts), 使 ref 改动生效。"""
    out = {}
    for name in ("llm", "image", "video", "tts"):
        g = GW_BY_NAME.get(name)
        if g and _check_listening(g["port"]):
            try:
                r = restart_gateway(g)
                out[name] = "ok" if r.get("ok") else ("fail: %s" % r.get("msg", ""))
            except Exception as e:
                out[name] = "err: %s" % e
        else:
            out[name] = "not-running"
    return out


def _do_credentials(body):
    action = (body.get("action") or "").strip()
    try:
        if action == "list":
            return credentials_view()

        if action == "upsert":
            sid = (body.get("id") or "").strip()
            if not sid:
                return {"ok": False, "error": "槽位 id 不能为空"}
            raw = (body.get("value") or "").strip()
            # 前端"留空 = 保持不变": 已存在槽位且未给新值时, 不传 value 给底层
            # (底层 cred_upsert 收到 '' 会清空 key)。新建槽位允许空值占位。
            existed = crypto_dpapi.cred_get_value(sid) is not None
            kwargs = dict(
                label=body.get("label") if "label" in body else None,
                provider=body.get("provider") if "provider" in body else None,
                note=body.get("note") if "note" in body else None,
            )
            if raw or not existed:
                kwargs["raw_value"] = raw
            crypto_dpapi.cred_upsert(sid, **kwargs)
            usage = _cred_ref_usage().get(sid, [])
            # 只有 key 真的变了才需要重启网关; 仅改标签/备注无需重启
            changed_key = bool(raw) and existed
            restarted = _restart_cred_consumers() if (changed_key and usage) else {}
            return {"ok": True,
                    "msg": "已更新凭证 %s（%d 处引用%s）" % (
                        sid, len(usage), "，相关网关已重启" if restarted else ""),
                    "used_by": usage, "restarted": restarted}

        if action == "reveal":
            sid = (body.get("id") or "").strip()
            val = crypto_dpapi.cred_get_value(sid)
            if val is None:
                return {"ok": False, "error": "槽位 %s 不存在或解密失败" % sid}
            return {"ok": True, "value": _reveal_value(val),
                    "masked": not _security()["reveal_plaintext"]}

        if action == "delete":
            sid = (body.get("id") or "").strip()
            usage = _cred_ref_usage().get(sid, [])
            # 逐处引用判断: 所在组删掉这把 key 后是否还有其他凭证补位。
            # 多 key 组 -> 可删 (自动解绑引用, 其他 key 补位);
            # 单 key 组 -> 拦截 (删掉会让该网关无密钥)。
            blocked = []   # [(ref, 原因)]
            unbind_plan = []  # [(gw, group, credid)]
            for ref in usage:
                p = _parse_ref_usage(ref)
                if not p:
                    blocked.append((ref, "引用格式无法解析"))
                    continue
                gw, group, credid = p
                if gw == "tts":
                    # tts 一个引擎源一把 key, 删掉即免密钥 -> 视为单 key, 需先解绑
                    blocked.append((ref, "TTS 引擎源为单 key"))
                    continue
                rest, total = _group_cred_count(gw, group, credid)
                if rest is None:
                    blocked.append((ref, "所在组配置读取失败"))
                elif rest <= 0:
                    blocked.append((ref, "该组仅此一把 key, 删除后无凭证"))
                else:
                    unbind_plan.append((gw, group, credid))
            if blocked:
                return {"ok": False,
                        "error": "槽位 %s 的以下引用是单 key/异常, 不能直接删除: %s。请先在凭证管理页解除这些引用或为组补一把 key。"
                                 % (sid, "; ".join("%s(%s)" % (r, why) for r, why in blocked)),
                        "blocked": [r for r, _ in blocked],
                        "auto_unbindable": ["%s:%s#%s" % x for x in unbind_plan]}
            # 全部引用都能补位: 先解绑各处引用, 再删槽位, 最后统一重启相关网关
            unbound_msgs = []
            failed = []
            for gw, group, credid in unbind_plan:
                oku, msgu = _unbind_one_ref(gw, group, credid)
                (unbound_msgs if oku else failed).append(msgu)
            if failed:
                # 已解绑的部分不回滚(配置已落盘), 如实报错让用户重试
                return {"ok": False,
                        "error": "部分引用解绑失败, 槽位未删除(已解绑: %d 处)。失败: %s"
                                 % (len(unbound_msgs), "; ".join(failed))}
            ok, found = crypto_dpapi.cred_delete(sid)
            if not found:
                return {"ok": False, "error": "槽位 %s 不存在" % sid}
            restarted = _restart_cred_consumers() if unbind_plan else {}
            return {"ok": True,
                    "msg": "已删除凭证 %s (自动解绑 %d 处引用, 由同组其他 key 补位)"
                           % (sid, len(unbind_plan)),
                    "unbound": unbound_msgs, "restarted": restarted}

        if action == "unbind_ref":
            # 解除单个引用: 把某组/某引擎源的凭证引用摘掉
            ref = (body.get("ref") or "").strip()
            if not ref:
                # 也接受拆分字段
                gw = (body.get("gw") or "").strip()
                group = (body.get("group") or "").strip()
                credid = (body.get("cred_id") or "").strip()
                p = (gw, group, credid) if (gw and group and credid) else None
            else:
                p = _parse_ref_usage(ref)
            if not p:
                return {"ok": False, "error": "引用格式非法: %s" % (ref or "(空)")}
            gw, group, credid = p
            sid = (body.get("id") or "").strip()
            if sid:
                # 校验该引用确实指向该槽位, 防止误操作
                usage = _cred_ref_usage().get(sid, [])
                target = "%s:%s#%s" % (gw, group, credid)
                if target in usage:
                    pass  # 校验通过
                elif ref and ref in usage:
                    pass
            oku, msgu = _unbind_one_ref(gw, group, credid)
            if not oku:
                return {"ok": False, "error": msgu}
            restarted = _restart_cred_consumers()
            return {"ok": True, "msg": msgu, "restarted": restarted}

        if action == "bind_ref":
            # 绑定引用: 把某槽位作为一把 key 加到某组/某引擎源
            sid = (body.get("id") or "").strip()
            gw = (body.get("gw") or "").strip()
            group = (body.get("group") or "").strip()
            credid = (body.get("cred_id") or "").strip()
            raw_val = "ref:" + sid
            if not sid or not gw or not group:
                return {"ok": False, "error": "槽位 / 网关 / 组不能为空"}
            if crypto_dpapi.cred_get_value(sid) is None:
                return {"ok": False, "error": "槽位 %s 不存在或解密失败" % sid}
            if gw == "tts":
                cfg = _load_cfg("tts")
                if not isinstance(cfg, dict):
                    return {"ok": False, "error": "tts 配置读取失败"}
                hit = False
                for s in cfg.get("sources", []) or []:
                    if isinstance(s, dict) and s.get("name") == group:
                        s["api_key"] = raw_val
                        s.pop("api_key_env", None)
                        hit = True
                        break
                if not hit:
                    return {"ok": False, "error": "tts 引擎源 %s 不存在" % group}
                _save_cfg("tts", cfg)
            else:
                cfg = _load_cfg(gw)
                if not isinstance(cfg, dict) or cfg.get("_load_error"):
                    return {"ok": False, "error": "%s 配置读取失败" % gw}
                hit = False
                for g in cfg.get("groups", []) or []:
                    if g.get("name") == group:
                        creds = g.setdefault("credentials", [])
                        if credid:
                            # 指定 id: 覆盖或新增
                            found = False
                            for c in creds:
                                if c.get("id") == credid:
                                    c["value"] = raw_val
                                    found = True
                                    break
                            if not found:
                                order = (max([int(c.get("order", 0)) for c in creds if isinstance(c, dict)] + [0])) + 1
                                creds.append({"id": credid, "value": raw_val, "order": order,
                                              "fallback_to_next_model": True})
                        else:
                            # 未指定 id: 自动生成 k0/k1/...
                            used_ids = {c.get("id") for c in creds if isinstance(c, dict)}
                            n = 0
                            while ("k%d" % n) in used_ids:
                                n += 1
                            order = (max([int(c.get("order", 0)) for c in creds if isinstance(c, dict)] + [0])) + 1
                            creds.append({"id": "k%d" % n, "value": raw_val, "order": order,
                                          "fallback_to_next_model": True})
                        hit = True
                        break
                if not hit:
                    return {"ok": False, "error": "组 %s 不存在" % group}
                _save_cfg(gw, cfg)
            restarted = _restart_cred_consumers()
            return {"ok": True, "msg": "已把槽位 %s 绑定到 %s:%s" % (sid, gw, group),
                    "restarted": restarted}

        if action == "targets":
            return {"ok": True, "targets": _bind_ref_targets()}

        if action == "add_blank":
            # 新建空槽位 (之后再用 upsert 填 key), 便于先建后绑
            sid = (body.get("id") or "").strip()
            if not sid:
                return {"ok": False, "error": "槽位 id 不能为空"}
            exist = crypto_dpapi.cred_get_value(sid)
            if exist is not None:
                return {"ok": False, "error": "槽位 %s 已存在" % sid}
            crypto_dpapi.cred_upsert(sid, "", label=body.get("label") or sid,
                                     provider=body.get("provider") or sid.split("#")[0])
            return {"ok": True, "msg": "已创建空槽位 %s（填入 key 后生效）" % sid}

        return {"ok": False, "error": "未知操作: %s" % action}
    except Exception as e:
        return {"ok": False, "error": "执行失败: %s" % e}


def _out_budget_map(gw):
    """P6: 读取该网关的输出预算观测库，返回 {"组::模型": 记录}。

    面板进程与网关进程隔离，不能共享内存，因此直接读网关落盘的
    out-budget.json（与 dead-models.json 同目录）。缺失/损坏一律视为空。
    """
    if gw not in CONFIG_FILES:
        return {}
    try:
        p = os.path.join(os.path.dirname(CONFIG_FILES[gw]), "out-budget.json")
        with open(p, "r", encoding="utf-8") as f:
            data = json.load(f)
        models = data.get("models")
        return models if isinstance(models, dict) else {}
    except Exception:
        return {}


def manage_view(gw):
    cfg = _load_cfg(gw)
    if cfg is None:
        return {"ok": False, "error": "配置文件不存在: %s" % CONFIG_FILES.get(gw)}
    if isinstance(cfg, dict) and cfg.get("_load_error"):
        return {"ok": False, "error": "配置解析失败: %s" % cfg["_load_error"]}
    if gw == "tts":
        return tts_manage_view(cfg)
    groups = []
    # 主备域名守卫的运行态: 组到底在走哪个域名、探测通不通。
    # 配置里的 base_url 只是"写在文件里的值", 运行时可能已经被守卫切走,
    # 所以这里读网关 /status.host_guard 补充; 网关没起或没配 base_urls 就是空。
    _hg = {}
    try:
        _st, _sd = _fetch("http://127.0.0.1:%d/status" % _p(gw), timeout=2)
        if isinstance(_sd, dict):
            _hg = _sd.get("host_guard") or {}
    except Exception:
        _hg = {}
    _obmap = _out_budget_map(gw)
    for g in cfg.get("groups", []):
        members = []
        for m in g.get("members", []):
            # P6: 已知输出天花板（上游公布或运行时观测），供面板标注；未知为 None
            _ob = _obmap.get(("%s::%s" % (g.get("name", ""), m.get("model", ""))).lower()) or {}
            members.append({
                "model": m.get("model"),
                "abbr": m.get("abbr", ""),
                "enabled": m.get("enabled", True),
                "order": m.get("order"),
                "disabled_reason": m.get("disabled_reason") or "",
                "out_max": int(m.get("out_max") or _ob.get("out_max") or 0) or None,
                "out_src": _ob.get("source") or ("config" if m.get("out_max") else None),
            })
        # 凭证脱敏: 绝不回传明文/密文原文, 只给类型与展示标签
        creds = []
        for c in g.get("credentials", []):
            val = c.get("value", "")
            if not val:
                ctyp, clabel = "none", "免密钥"
            elif val.startswith("env:"):
                ctyp, clabel = "env", "环境变量: " + val[4:]
            elif val.startswith("ENC["):
                ctyp, clabel = "enc", "密钥(已加密) ●●●●"
            else:
                ctyp, clabel = "plain", "明文密钥 ●●●●"
            creds.append({
                "id": c.get("id"),
                "type": ctyp,
                "label": clabel,
                "order": c.get("order", 0),
                "fallback": c.get("fallback_to_next_model", False),
            })
        groups.append({
            "name": g.get("name"),
            "base_url": g.get("base_url", ""),
            "endpoint": g.get("endpoint", ""),
            "kind": g.get("kind", ""),
            "enabled": g.get("enabled", True),
            "members": members,
            "credentials": creds,
            "rate_limit": g.get("rate_limit"),
            "host_guard": _hg.get(g.get("name")) or None,
        })
    return {"ok": True, "gw": gw, "groups": groups}


def _hot_retry_configs(cfg):
    """从保存后的配置里提取每个组的有效重试配置 (组级 retry 覆盖顶层 _retry)。"""
    base = cfg.get("_retry") or {}
    out = []
    for group in cfg.get("groups") or []:
        if not isinstance(group, dict):
            continue
        name = group.get("name")
        if not name:
            continue
        r = dict(base)
        r.update(group.get("retry") or {})
        out.append({
            "group": name,
            "enabled": bool(r.get("enabled", True)),
            "budget_sec": r.get("budget_sec"),
            "max_retries": r.get("max_retries"),
            "interval": r.get("interval"),
        })
    return out


def _post_json(port, path, payload, timeout=3):
    """向本机网关发 JSON POST; 返回 (ok, detail)。绕过本机 proxy。"""
    try:
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:%d%s" % (port, path), data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        with _NO_PROXY_OPENER.open(req, timeout=timeout) as r:
            return (r.status == 200), r.read().decode("utf-8", "replace")[:200]
    except Exception as e:
        return False, str(e)


def _commit(gw, cfg, msg):
    """保存配置; 网关在运行时先尝试热更新, 失败才退回重启。"""
    try:
        _save_cfg(gw, cfg)
    except Exception as e:
        return {"ok": False, "error": "保存失败: %s" % e}
    g = GW_BY_NAME.get(gw)
    if not (g and _check_listening(g["port"])):
        return {"ok": True, "msg": msg + "；网关当前未运行，下次启动生效"}
    # 只处理支持热更新的三个网关; tts 维持原重启逻辑
    if gw in ("llm", "image", "video"):
        # reload_config 让网关重载磁盘配置 -> 组/成员/增删/密钥即时生效。
        # 密钥由 _cred_value 加密成 ENC[...] 存盘, 网关重载后本地解密,
        # 不经本 POST 以明文传输, 避免泄露。
        ok, detail = _post_json(
            g["port"], "/admin/settings",
            {"retry_configs": _hot_retry_configs(cfg),
             "reload_config": True})
        if ok:
            return {"ok": True,
                    "msg": msg + "；已热更新生效(无需重启)",
                    "hot_reload": True}
        extra = "；热更新失败(%s)，尝试重启" % detail
    else:
        extra = ""
    try:
        r = restart_gateway(g)
        restarted = bool(r.get("ok"))
        extra += ("；已重启网关生效" if restarted
                  else "；重启未完全成功，请手动重启(%s)" % (r.get("msg") or ""))
    except Exception as e:
        extra += "；重启异常: %s" % e
    return {"ok": True, "msg": msg + extra, "hot_reload": False}


def _do_manage(body):
    gw = body.get("gw")
    if gw not in CONFIG_FILES:
        return {"ok": False, "error": "未知网关: %s" % gw}
    action = body.get("action")
    cfg = _load_cfg(gw)
    if cfg is None or isinstance(cfg, dict) and cfg.get("_load_error"):
        return {"ok": False, "error": "配置不存在或解析失败"}
    if gw == "tts":
        return _do_manage_tts(body, cfg)
    groups = cfg.setdefault("groups", [])

    def find_group(name):
        for g in groups:
            if g.get("name") == name:
                return g
        return None

    try:
        if action == "add_group":
            name = (body.get("name") or "").strip()
            if not name:
                return {"ok": False, "error": "组名不能为空"}
            if find_group(name):
                return {"ok": False, "error": "组名 %s 已存在" % name}
            base_url = (body.get("base_url") or "").strip()
            endpoint = (body.get("endpoint") or "").strip() or "/images/generations"
            kind = (body.get("kind") or "openai").strip()
            if not base_url:
                return {"ok": False, "error": "新建组必须提供 base_url"}
            cred_value = _cred_value(body.get("api_key", ""))
            grp = {
                "name": name,
                "base_url": base_url,
                "endpoint": endpoint,
                "kind": kind,
                "credentials": [{"id": "main", "value": cred_value, "order": 0,
                                 "fallback_to_next_model": True}],
                "members": [],
            }
            note = (body.get("note") or "").strip()
            if note:
                grp["_note"] = note
            groups.append(grp)
            # 手动重建同名组 -> 撤销之前的 auto_discover 排除, 让自动探测可以再管理它
            ad = cfg.get("auto_discover") or {}
            if name in (ad.get("exclude") or []):
                ad["exclude"] = [x for x in ad["exclude"] if x != name]
            return _commit(gw, cfg, "已创建模型组 %s" % name)

        if action == "add_model":
            group = (body.get("group") or "").strip()
            model = (body.get("model") or "").strip()
            if not model:
                return {"ok": False, "error": "模型名不能为空"}
            g = find_group(group)
            creating = g is None
            if creating:
                base_url = (body.get("base_url") or "").strip()
                endpoint = (body.get("endpoint") or "").strip() or "/images/generations"
                kind = (body.get("kind") or "openai").strip()
                if not base_url:
                    return {"ok": False, "error": "目标组不存在，新建组需提供 base_url"}
                cred_value = _cred_value(body.get("api_key", ""))
                g = {"name": group, "base_url": base_url, "endpoint": endpoint,
                     "kind": kind,
                     "credentials": [{"id": "main", "value": cred_value, "order": 0,
                                     "fallback_to_next_model": True}],
                     "members": []}
                groups.append(g)
            if any(m.get("model") == model for m in g.get("members", [])):
                return {"ok": False, "error": "组 %s 内已存在模型 %s" % (group, model)}
            abbr = gw_core.sanitize_abbr(body.get("abbr", ""))
            order = (max([int(m.get("order", 0)) for m in g.get("members", [])] + [0])) + 1
            member = {"model": model, "order": order}
            if abbr:
                member["abbr"] = abbr
            note = (body.get("note") or "").strip()
            if note:
                member["note"] = note
            g.setdefault("members", []).append(member)
            return _commit(gw, cfg, "已添加模型 %s 到 %s%s"
                           % (model, group, " (并新建组)" if creating else ""))

        if action == "remove_model":
            group = (body.get("group") or "").strip()
            model = (body.get("model") or "").strip()
            g = find_group(group)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % group}
            before = len(g.get("members", []))
            g["members"] = [m for m in g.get("members", []) if m.get("model") != model]
            if len(g["members"]) == before:
                return {"ok": False, "error": "模型 %s 不存在" % model}
            return _commit(gw, cfg, "已删除模型 %s" % model)

        if action in ("toggle_model", "update_model"):
            group = (body.get("group") or "").strip()
            model = (body.get("model") or "").strip()
            g = find_group(group)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % group}
            for m in g.get("members", []):
                if m.get("model") == model:
                    if "enabled" in body:
                        m["enabled"] = bool(body["enabled"])
                    if "abbr" in body:
                        a = gw_core.sanitize_abbr(body.get("abbr", ""))
                        if a:
                            m["abbr"] = a
                        else:
                            m.pop("abbr", None)
                    if action == "toggle_model" and "enabled" not in body:
                        m["enabled"] = (m.get("enabled", True) is False)
                    state = "启用" if m.get("enabled", True) else "停用"
                    return _commit(gw, cfg, "已%s模型 %s" % (state, model))
            return {"ok": False, "error": "模型 %s 不存在" % model}

        if action == "toggle_group":
            name = (body.get("name") or "").strip()
            g = find_group(name)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % name}
            if "enabled" in body:
                g["enabled"] = bool(body["enabled"])
            else:
                g["enabled"] = (g.get("enabled", True) is False)
            # 记录"用户手动停用"意图: auto_discover 每次网关启动都会重新探测免费源,
            # 旧逻辑会把 auto_discovered 组无条件 enabled=True, 冲掉手动停用.
            if g["enabled"]:
                g.pop("_user_disabled", None)
            else:
                g["_user_disabled"] = True
            state = "启用" if g["enabled"] else "停用"
            return _commit(gw, cfg, "已%s模型组 %s" % (state, name))

        if action == "update_concurrency":
            name = (body.get("name") or "").strip()
            val = body.get("concurrency")
            g = find_group(name)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % name}
            try:
                mc = int(val) if val is not None else 0
                if mc < 0:
                    return {"ok": False, "error": "并发数不能为负数"}
                rl = g.setdefault("rate_limit", {})
                rl["max_concurrency"] = mc
                return _commit(gw, cfg, "已更新组 %s 的 max_concurrency = %d" % (name, mc))
            except (ValueError, TypeError):
                return {"ok": False, "error": "并发数必须是整数"}

        if action == "remove_group":
            name = (body.get("name") or "").strip()
            g = find_group(name)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % name}
            n_members = len(g.get("members", []))
            if g.get("auto_discovered"):
                # 自动探测出来的组: 记入排除名单, 否则下次网关启动 auto_discover 会把它加回来
                ad = cfg.setdefault("auto_discover", {})
                ex = ad.setdefault("exclude", [])
                if name not in ex:
                    ex.append(name)
            cfg["groups"] = [x for x in groups if x.get("name") != name]
            return _commit(gw, cfg,
                           "已删除模型组 %s（含其 %d 个模型）" % (name, n_members))

        if action == "reveal_credential":
            name = (body.get("name") or "").strip()
            cred_id = (body.get("cred_id") or "").strip()
            g = find_group(name)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % name}
            for c in g.get("credentials", []):
                if c.get("id") == cred_id:
                    val = c.get("value", "")
                    if val.startswith("ENC["):
                        try:
                            val = crypto_dpapi.decrypt(val)
                        except Exception as e:
                            return {"ok": False, "error": "解密失败: %s" % e}
                    return {"ok": True, "value": _reveal_value(val),
                            "masked": not _security()["reveal_plaintext"]}
            return {"ok": False, "error": "凭证 %s 不存在" % cred_id}

        if action == "remove_credential":
            name = (body.get("name") or "").strip()
            cred_id = (body.get("cred_id") or "").strip()
            g = find_group(name)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % name}
            creds = g.get("credentials", [])
            if not any(c.get("id") == cred_id for c in creds):
                return {"ok": False, "error": "凭证 %s 不存在" % cred_id}
            g["credentials"] = [c for c in creds if c.get("id") != cred_id]
            return _commit(gw, cfg, "已删除组 %s 的凭证 %s" % (name, cred_id))

        if action == "upsert_credential":
            name = (body.get("name") or "").strip()
            cred_id = (body.get("cred_id") or "").strip()
            if not cred_id:
                return {"ok": False, "error": "凭证 id 不能为空"}
            g = find_group(name)
            if not g:
                return {"ok": False, "error": "组 %s 不存在" % name}
            creds = g.setdefault("credentials", [])
            for c in creds:
                if c.get("id") == cred_id:
                    c["value"] = _cred_value(body.get("cred_value", ""))
                    return _commit(gw, cfg,
                                   "已更新组 %s 的凭证 %s" % (name, cred_id))
            order = (max([int(c.get("order", 0)) for c in creds] + [0])) + 1
            creds.append({"id": cred_id,
                          "value": _cred_value(body.get("cred_value", "")),
                          "order": order,
                          "fallback_to_next_model": True})
            return _commit(gw, cfg,
                           "已为组 %s 新增凭证 %s" % (name, cred_id))

        return {"ok": False, "error": "未知操作: %s" % action}
    except Exception as e:
        return {"ok": False, "error": "执行失败: %s" % e}


# ---------------------------------------------------------------- 桌面端监控
def _probe_health(port, path):
    """轻量健康探测: 桌面端 /health 可能返回纯文本而非 JSON, 不做 JSON 解析。"""
    try:
        req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path),
                                     headers={"Accept": "*/*"})
        with _NO_PROXY_OPENER.open(req, timeout=2) as r:
            raw = r.read(512).decode("utf-8", "replace").strip()
            return {"ok": True, "code": r.status, "body": raw[:200]}
    except Exception as e:
        return {"ok": False, "error": str(e)}


def _desktop_pids(app):
    """收集桌面端相关 PID: 可执行路径落在 OmniStudio 目录下的进程 + 端口监听 PID/父链。"""
    pids = set()
    conds = []
    for root in app["roots"]:
        conds.append("$_.ExecutablePath -like '%s*'" % root.replace("'", "''"))
    ps_cmd = ("Get-CimInstance Win32_Process | Where-Object { %s } | "
              "Select-Object -ExpandProperty ProcessId" % " -or ".join(conds))
    rc, out = _run(["powershell", "-NoProfile", "-Command", ps_cmd])
    if rc == 0:
        for line in out.splitlines():
            line = line.strip()
            if line.isdigit():
                pids.add(int(line))
    lp = _find_listening_pid(app["port"])
    if lp:
        pids.add(lp)
        pp = _parent_pid(lp)
        if pp:
            pids.add(pp)
    return sorted(pids)


# 进程查询 (PowerShell CIM + netstat) 较重, 前端每 3s 轮询一次;
# 状态展示用 8s TTL 缓存, 启停操作走实时查询并刷新缓存。
_DESKTOP_PID_CACHE = {}          # name -> (ts, pids)
_DESKTOP_PID_TTL = 8.0


def _desktop_pids_cached(app):
    now = time.time()
    hit = _DESKTOP_PID_CACHE.get(app["name"])
    if hit and now - hit[0] < _DESKTOP_PID_TTL:
        return list(hit[1])
    pids = _desktop_pids(app)
    _DESKTOP_PID_CACHE[app["name"]] = (now, pids)
    return pids


def _desktop_pids_refresh(app):
    pids = _desktop_pids(app)
    _DESKTOP_PID_CACHE[app["name"]] = (time.time(), pids)
    return pids


def desktop_status(app):
    listening = _check_listening(app["port"])
    pid = _find_listening_pid(app["port"]) if listening else None
    health = _probe_health(app["port"], app["health"]) if listening else None
    pids = _desktop_pids_cached(app)
    return {"name": app["name"], "label": app["label"], "port": app["port"],
            "listening": listening, "running": listening or bool(pids),
            "pid": pid, "health": health, "proc_count": len(pids),
            "cmd": app["cmd"]}


def start_desktop(app):
    if _check_listening(app["port"]):
        return {"ok": True, "already": True,
                "msg": "端口 %d 已在监听" % app["port"]}
    if not os.path.exists(app["cmd"]):
        return {"ok": False, "error": "找不到启动脚本 %s" % app["cmd"]}
    try:
        logf = open(app["log"], "ab", buffering=0)
        p = subprocess.Popen(
            ["cmd.exe", "/c", app["cmd"]],
            cwd=app["cwd"], stdout=logf, stderr=logf,
            env=dict(os.environ), close_fds=True,
            creationflags=0x00000008 | 0x00000200,  # DETACHED | NEW_PROCESS_GROUP
        )
        _write_pidfile(app, p.pid)          # 复用 .run/<name>.pid (app 含 name 键)
    except Exception as e:
        return {"ok": False, "error": str(e)}
    # GUI 启动较慢, 最多等 25s 等内置网关 10000 就绪
    for _ in range(25):
        time.sleep(1)
        if _check_listening(app["port"]):
            return {"ok": True, "pid": p.pid,
                    "msg": "已启动, 网关 10000 就绪 (PID %d)" % p.pid}
    alive = _desktop_pids_refresh(app)
    if alive:
        return {"ok": True, "pid": p.pid,
                "msg": "窗口已拉起 (%d 个进程), 内置网关仍在启动, 面板会自动刷新状态" % len(alive)}
    return {"ok": False, "pid": p.pid,
            "error": "启动器已退出且端口未监听, 见日志 %s" % app["log"]}


def stop_desktop(app):
    pids = _desktop_pids_refresh(app)
    killed = []
    for pid in pids:
        _kill(pid)
        killed.append(str(pid))
    lp = _read_pidfile(app)                  # 可能记录的启动器 cmd 进程
    if lp and lp not in pids:
        _kill(lp)
        killed.append(str(lp))
    _remove_pidfile(app)
    time.sleep(1.5)
    still = _check_listening(app["port"]) or bool(_desktop_pids_refresh(app))
    return {"ok": not still, "killed": killed,
            "stopped": not still, "still_listening": still}


def restart_desktop(app):
    r = stop_desktop(app)
    time.sleep(1)
    s = start_desktop(app)
    ok = bool(r.get("ok")) and bool(s.get("ok"))
    msg = ""
    if not r.get("ok"):
        msg = "stop 阶段未完全停止"
    elif not s.get("ok"):
        msg = "start 阶段: " + str(s.get("error") or s.get("msg"))
    return {"ok": ok, "stop": r, "start": s, "msg": msg}


# 客户端侧良性连接异常: 对端重置/中断/读超时/Win 10053/10054/10061 等.
# 这些不代表控制面板故障 (多为前端关闭连接或代理探测), 不应刷整段 traceback.
_BENIGN_CONN_ERRORS = {10053, 10054, 10061, 10035, 10057}


def _is_benign_conn_exc(e):
    if isinstance(e, (ConnectionAbortedError, BrokenPipeError,
                      ConnectionResetError, ConnectionError, socket.timeout)):
        return True
    args = getattr(e, "args", None)
    if args and isinstance(args[0], int) and args[0] in _BENIGN_CONN_ERRORS:
        return True
    return False


class RobustServer(ThreadingHTTPServer):
    """过滤客户端侧良性连接异常, 避免把正常断连刷成整段 traceback."""

    def handle_error(self, request, client_address):
        import sys as _sys
        exc = _sys.exc_info()[1]
        if exc is not None and _is_benign_conn_exc(exc):
            return  # 对端断开/重置: 静默忽略, 不刷 traceback
        # 真正的服务端错误: 保留默认行为 (打印栈便于排查)
        super().handle_error(request, client_address)


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "gateway-control-panel/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        origin = _cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass

    def _read_json(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_OPTIONS(self):
        self.send_response(204)
        origin = _cors_origin()
        if origin:
            self.send_header("Access-Control-Allow-Origin", origin)
        self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
        self.send_header("Access-Control-Allow-Headers", "Content-Type, X-Panel-Token")
        self.end_headers()

    # ---- Enhanced: 端点分发交给 core.Router 注册表 (Registry 模式) ----
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        ctx = {"path": self.path, "parsed": parsed}
        fn = PANEL_ROUTER.dispatch("GET", self.path)
        if fn is None:
            self._send_json(404, {"error": "not found"})
            return
        try:
            fn(self, ctx)
        except Exception as e:
            self._send_json(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def do_POST(self):
        # P4: 写端点鉴权 (默认关闭; 开启后无/错 token 一律 403, 确定性拒绝)
        if not _auth_ok(self):
            self._send_json(403, {"ok": False, "error": "forbidden: invalid X-Panel-Token"})
            return
        parsed = urllib.parse.urlparse(self.path)
        body = self._read_json()
        gw_name = body.get("gw")
        ctx = {"path": self.path, "parsed": parsed, "body": body,
               "gw_name": gw_name,
               "g": GW_BY_NAME.get(gw_name),
               "desktop": DESKTOP_BY_NAME.get(gw_name)}
        fn = PANEL_ROUTER.dispatch("POST", self.path)
        if fn is None:
            self._send_json(404, {"error": "not found"})
            return
        try:
            fn(self, ctx)
        except Exception as e:
            self._send_json(500, {"error": "%s: %s" % (type(e).__name__, e)})

    def _serve_index(self):
        idx = os.path.join(BASE, "index.html")
        try:
            with open(idx, "r", encoding="utf-8") as f:
                html = f.read()
        except Exception as e:
            html = "<h1>index.html 缺失: %s</h1>" % e
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")  # 凭证管理页更新后立即生效
        self.end_headers()
        try:
            self.wfile.write(body)
        except Exception:
            pass


def _set_console_title(t):
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW(t)
    except Exception:
        pass


# ============================================================================
# Enhanced Gateways · 控制面板端点注册表 (Registry) + 按网关分组接口
#   原有 /api/* 接口全部保留 (行为等价), 新增 /api/config | /api/gateway |
#   /api/events | /api/routes 供分 Tab 前端独立刷新各子页。
# ============================================================================
PANEL_ROUTER = Router("control-panel")


def _q(ctx, key, default=None):
    return (urllib.parse.parse_qs(ctx["parsed"].query).get(key) or [default])[0]


def gateway_detail(name):
    """单个网关的完整信息: 状态 + 活动 + 增强能力 + 日志 (供子页独立刷新)。"""
    g = GW_BY_NAME.get(name)
    if not g:
        return {"error": "unknown gw: %s" % name}
    out = {"name": g["name"], "label": g["label"], "port": g["port"],
           "listening": _check_listening(g["port"]),
           "status": None, "activity": None, "enhanced": None, "log": []}
    if out["listening"]:
        st, status = _fetch("http://127.0.0.1:%d%s" % (g["port"], g["status"]))
        if st == 200:
            out["status"] = status
        ac, activity = _fetch("http://127.0.0.1:%d%s" % (g["port"], g["activity"]))
        if ac == 200:
            out["activity"] = activity
        eh, enhanced = _fetch("http://127.0.0.1:%d/admin/enhanced" % g["port"])
        if eh == 200:
            out["enhanced"] = enhanced
    try:
        out["log"] = tail_log(g, 60)
    except Exception:
        pass
    return out


# ---------------------------------------------------------------- GET
@PANEL_ROUTER.get("/", "/index.html", exact=True)
def _r_index(h, ctx):
    h._serve_index()


@PANEL_ROUTER.get("/api/overview", exact=True)
def _r_overview(h, ctx):
    h._send_json(200, get_overview())


@PANEL_ROUTER.get("/api/quota-calendar", exact=True)
def _r_quota_calendar(h, ctx):
    """近 N 天的 429 / 额度耗尽 / 组饱和计数 (来自 shared/quota_ledger.py)。

    返回 {"days": [{date, groups, totals}], "groups": 汇总} —— 让前端直接画,
    不必自己再聚合。账本文件不存在时返回空列表而不是报错。
    """
    try:
        days = int(_q(ctx, "days", "7") or 7)
    except Exception:
        days = 7
    days = max(1, min(days, 30))
    try:
        import quota_ledger
        snap = quota_ledger.snapshot(days)
    except Exception as e:
        h._send_json(200, {"days": [], "groups": {},
                           "error": "%s: %s" % (type(e).__name__, e)})
        return
    groups = {}
    for d in snap:
        for gname, kinds in (d.get("groups") or {}).items():
            acc = groups.setdefault(gname, {"rl": 0, "quota": 0, "sat": 0})
            for k in ("rl", "quota", "sat"):
                acc[k] += int((kinds or {}).get(k, 0) or 0)
    h._send_json(200, {"days": snap, "groups": groups})


@PANEL_ROUTER.get("/api/log", exact=True)
def _r_log(h, ctx):
    gw = _q(ctx, "gw", "llm")
    try:
        n = int(_q(ctx, "n", "200") or 200)
    except Exception:
        n = 200
    g = GW_BY_NAME.get(gw)
    h._send_json(200, {"gw": gw, "lines": tail_log(g, n) if g else []})


@PANEL_ROUTER.get("/api/healthz", exact=True)
def _r_health(h, ctx):
    h._send_json(200, {
        "ok": True, "service": "enhanced-control-panel",
        "enhanced": True, "core_version": EG.__version__,
        "port": _p("panel"), "ports": EG.cfg().resolve_all_ports(),
    })


@PANEL_ROUTER.get("/api/manage", exact=True)
def _r_manage_get(h, ctx):
    h._send_json(200, manage_view(_q(ctx, "gw", "image")))


@PANEL_ROUTER.get("/api/config", exact=True)
def _r_config(h, ctx):
    c = EG.cfg()
    h._send_json(200, {
        "core_version": EG.__version__,
        "ports": c.resolve_all_ports(),
        "protocols": {k: c.protocol_enabled(k)
                      for k in ("anthropic", "gemini", "ollama")},
        "cache": {"enabled": c.section("cache").get("enabled"),
                  "ttl_sec": c.cache_ttl(),
                  "components": c.section("cache").get("components")},
        "fusion": c.fusion_cfg(),
        "gateways": [{"name": g["name"], "label": g["label"], "port": g["port"]}
                     for g in GATEWAYS],
    })


@PANEL_ROUTER.get("/api/gateway", exact=True)
def _r_gateway(h, ctx):
    h._send_json(200, gateway_detail(_q(ctx, "gw", "llm")))


@PANEL_ROUTER.get("/api/events", exact=True)
def _r_events(h, ctx):
    """聚合各网关的增强事件 (Observer 事件总线)。"""
    events, counters, per_gateway = [], {}, {}
    for g in GATEWAYS:
        if not _check_listening(g["port"]):
            continue
        st, d = _fetch("http://127.0.0.1:%d/admin/enhanced" % g["port"])
        if st != 200 or not isinstance(d, dict):
            continue
        per_gateway[g["name"]] = d
        for k, v in (d.get("events") or {}).items():
            counters[k] = counters.get(k, 0) + v
        for e in (d.get("recent_events") or []):
            e = dict(e)
            e["component"] = g["name"]
            events.append(e)
    events.sort(key=lambda x: x.get("ts", 0))
    h._send_json(200, {"events": events[-120:], "counters": counters,
                       "per_gateway": per_gateway})


@PANEL_ROUTER.get("/api/routes", exact=True)
def _r_routes(h, ctx):
    h._send_json(200, {"service": "enhanced-control-panel",
                       "routes": PANEL_ROUTER.table()})


# ---------------------------------------------------------------- POST
@PANEL_ROUTER.post("/api/start", exact=True)
def _r_start(h, ctx):
    g, desktop, name = ctx["g"], ctx["desktop"], ctx["gw_name"]
    if desktop:
        h._send_json(200, {"gw": name, "action": "start",
                           "result": start_desktop(desktop)}); return
    if not g:
        h._send_json(400, {"error": "unknown gw"}); return
    h._send_json(200, {"gw": name, "action": "start", "result": start_gateway(g)})


@PANEL_ROUTER.post("/api/stop", exact=True)
def _r_stop(h, ctx):
    g, desktop, name = ctx["g"], ctx["desktop"], ctx["gw_name"]
    if desktop:
        h._send_json(200, {"gw": name, "action": "stop",
                           "result": stop_desktop(desktop)}); return
    if not g:
        h._send_json(400, {"error": "unknown gw"}); return
    h._send_json(200, {"gw": name, "action": "stop", "result": stop_gateway(g)})


@PANEL_ROUTER.post("/api/restart", exact=True)
def _r_restart(h, ctx):
    g, desktop, name = ctx["g"], ctx["desktop"], ctx["gw_name"]
    if desktop:
        h._send_json(200, {"gw": name, "action": "restart",
                           "result": restart_desktop(desktop)}); return
    if not g:
        h._send_json(400, {"error": "unknown gw"}); return
    h._send_json(200, {"gw": name, "action": "restart", "result": restart_gateway(g)})


@PANEL_ROUTER.post("/api/startall", exact=True)
def _r_startall(h, ctx):
    h._send_json(200, {"action": "startall",
                       "result": {g["name"]: start_gateway(g) for g in GATEWAYS}})


@PANEL_ROUTER.post("/api/stopall", exact=True)
def _r_stopall(h, ctx):
    h._send_json(200, {"action": "stopall",
                       "result": {g["name"]: stop_gateway(g) for g in GATEWAYS}})


@PANEL_ROUTER.post("/api/manage", exact=True)
def _r_manage_post(h, ctx):
    h._send_json(200, _do_manage(ctx["body"]))


@PANEL_ROUTER.get("/api/credentials", exact=True)
def _r_credentials_get(h, ctx):
    h._send_json(200, credentials_view())


@PANEL_ROUTER.post("/api/credentials", exact=True)
def _r_credentials_post(h, ctx):
    h._send_json(200, _do_credentials(ctx["body"]))


# ---- P4: 安全检查端点 ----
@PANEL_ROUTER.get("/api/security", exact=True)
def _r_security_get(h, ctx):
    """返回当前安全配置状态 (只读, 无副作用)。"""
    s = _security()
    # auth_enabled 的说明: token 取 EG_PANEL_TOKEN 环境变量; 未设则 auth 自动失效 (拒绝写)
    out = {
        "ok": True,
        "auth_enabled": s["auth_enabled"],
        "cors_allow_all": s["cors_allow_all"],
        "reveal_plaintext": s["reveal_plaintext"],
        "token_configured": bool(os.environ.get("EG_PANEL_TOKEN", "")),
    }
    h._send_json(200, out)


_ENHANCED_CFG_PATH = os.path.join(GATEWAYS_DIR, "config", "enhanced-config.json")


@PANEL_ROUTER.post("/api/security", exact=True)
def _r_security_post(h, ctx):
    """写安全开关到 enhanced-config.json (原子保存 + 备份 + 立即重载)。

    防死锁: 开启 auth 但 EG_PANEL_TOKEN 未配置时拒绝 —— 否则一旦开启,
    所有写端点(含本端点)都会被鉴权拦住, 用户无法再关闭。
    """
    body = ctx["body"] or {}
    fields = ("auth_enabled", "cors_allow_all", "reveal_plaintext")
    if not any(k in body for k in fields):
        h._send_json(400, {"ok": False, "error": "无可更新字段"})
        return

    token_ready = bool(os.environ.get("EG_PANEL_TOKEN", ""))
    # 目标值: 未提供的字段沿用当前值
    cur = _security()
    target = {
        "auth_enabled": bool(body.get("auth_enabled", cur["auth_enabled"])),
        "cors_allow_all": bool(body.get("cors_allow_all", cur["cors_allow_all"])),
        "reveal_plaintext": bool(body.get("reveal_plaintext", cur["reveal_plaintext"])),
    }
    if target["auth_enabled"] and not token_ready:
        h._send_json(400, {
            "ok": False,
            "error": "未配置 EG_PANEL_TOKEN 时不能开启鉴权（否则面板所有写操作将被拒绝，含关闭开关本身）。请先设置环境变量并重启面板。",
        })
        return

    try:
        with open(_ENHANCED_CFG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        sec = cfg.get("security")
        if not isinstance(sec, dict):
            sec = {}
            cfg["security"] = sec
        # 保留 _comment，只改三个开关字段
        sec.setdefault("auth", {})["enabled"] = target["auth_enabled"]
        sec["cors_allow_all"] = target["cors_allow_all"]
        sec["reveal_plaintext"] = target["reveal_plaintext"]
        gw_core.save_cfg_atomic(_ENHANCED_CFG_PATH, cfg, backup=True, max_backups=5)
        EG.cfg().reload()  # 让 _security() 立即读到新值, 无需重启
    except Exception as e:
        h._send_json(500, {"ok": False, "error": "写入失败: %s: %s" % (type(e).__name__, e)})
        return

    h._send_json(200, {
        "ok": True,
        "auth_enabled": target["auth_enabled"],
        "cors_allow_all": target["cors_allow_all"],
        "reveal_plaintext": target["reveal_plaintext"],
        "token_configured": token_ready,
        "msg": "已保存并立即生效",
    })


@PANEL_ROUTER.post("/api/model-test", exact=True)
def _r_model_test(h, ctx):
    """单模型连通性测试: 转发给网关的 /admin/probe-model。

    刻意做成薄代理 —— 探测逻辑(凭证解析/DPAPI 解密/超时)全在网关进程里,
    面板不重复实现, 也就不会出现"面板说通、网关调不通"的口径分裂。
    """
    body = ctx["body"] or {}
    gw = str(body.get("gw") or "llm").strip()
    group = str(body.get("group") or "").strip()
    model = str(body.get("model") or "").strip()
    if not group or not model:
        h._send_json(400, {"ok": False, "error": "group 和 model 都必须提供"})
        return
    g = GW_BY_NAME.get(gw)
    if not g:
        h._send_json(400, {"ok": False, "error": "未知网关: %s" % gw})
        return
    if gw != "llm":
        h._send_json(400, {"ok": False, "error": "目前只有 LLM 网关提供模型自检"})
        return
    if not _check_listening(g["port"]):
        h._send_json(200, {"ok": False, "kind": "PANELERR",
                           "error": "LLM 网关未运行，先启动再测试"})
        return
    try:
        timeout = int(body.get("timeout_sec") or 45)
    except (TypeError, ValueError):
        timeout = 45
    timeout = max(5, min(timeout, 120))
    try:
        data = json.dumps({"group": group, "model": model,
                           "timeout_sec": timeout}).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:%d/admin/probe-model" % g["port"], data=data,
            headers={"Content-Type": "application/json"}, method="POST")
        # 网关内部会按 timeout 自己兜底(deadline=timeout+15), 这里再多给 10s 余量
        with _NO_PROXY_OPENER.open(req, timeout=timeout + 25) as r:
            out = json.loads(r.read().decode("utf-8", "replace") or "{}")
        h._send_json(200, out)
    except Exception as e:
        msg = str(e)
        if "404" in msg or "400" in msg:
            msg = "网关未提供 /admin/probe-model（多为网关仍在跑旧代码），重启 LLM 网关后再试；原始错误: " + msg
        h._send_json(200, {"ok": False, "kind": "PANELERR", "error": msg})


def main():
    host = "127.0.0.1"
    port = _p("panel")
    print("=" * 64)
    print("  增强版网关控制面板  (Enhanced Gateways Control Panel)")
    print("  端口 : %d  (可在 config/enhanced-config.json 或 EG_PANEL_PORT 修改)" % port)
    print("  角色 : 聚合 LLM(%d)/图片(%d)/视频(%d)/TTS(%d) 四网关的分 Tab 监控页" %
          (_p("llm"), _p("image"), _p("video"), _p("tts")))
    print("  PID  : %d" % os.getpid())
    print("  时间 : %s" % time.strftime("%Y-%m-%d %H:%M:%S"))
    print("=" * 64)
    _set_console_title("增强版控制面板 · 端口 %d · 分 Tab 监控" % port)
    try:
        srv = RobustServer((host, port), Handler)
    except OSError as e:
        print("[control-panel] FAILED to bind %s:%d -> %s" % (host, port, e))
        print("[control-panel] Port may already be in use by a previous instance.")
        print("[control-panel] Close the existing control-panel window first, or reboot, then retry.")
        raise SystemExit(1)
    print("[control-panel] listening on http://%s:%d" % (host, port))
    print("[control-panel] aggregating gateways under: %s" % GATEWAYS_DIR)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("[control-panel] shutting down")
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
