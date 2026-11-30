"""
四网关（LLM / 图片 / 视频 / TTS）实时状态监控
用法：
  python watch_gateways.py        # 持续刷新（每 5 秒）
  python watch_gateways.py --once # 单次快照
  python watch_gateways.py --json # 输出 JSON（供其他程序消费）
"""
import argparse, json, os, sys, time
from datetime import datetime
from urllib.request import urlopen, Request, build_opener, ProxyHandler
from urllib.error import URLError

# 共享模块 (novai_quota) 在 ./shared/ 下
_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.dirname(_HERE)
_SHARED = os.path.join(_ROOT, "shared")
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)
# Enhanced: 端口统一从 core.config 解析 (env > enhanced-config.json > 默认)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)
from core.config import cfg as _eg_cfg

C = {
    "bold":   "\033[1m",
    "red":    "\033[91m",
    "green":  "\033[92m",
    "yellow": "\033[93m",
    "blue":   "\033[94m",
    "magenta":"\033[95m",
    "cyan":   "\033[96m",
    "white":  "\033[97m",
    "bg":     "\033[43m",
    "dim":    "\033[2m",
    "reset":  "\033[0m",
}

def c(s, color):
    return C.get(color, "") + s + C["reset"]

def ok():   return c("●", "green")
def warn(): return c("●", "yellow")
def bad():  return c("●", "red")
def dim(s): return c(s, "dim")

# ── 基础 ──────────────────────────────────────────────

# 本地端口探测必须绕过系统 http_proxy, 否则未启动的端口会变成 502 Bad Gateway 误报
_LOOPBACK_OPENER = build_opener(ProxyHandler({}))

def get_status(port: int) -> dict:
    try:
        with _LOOPBACK_OPENER.open(f"http://127.0.0.1:{port}/status", timeout=3) as r:
            return json.loads(r.read())
    except URLError as e:
        if isinstance(getattr(e, "reason", None), ConnectionRefusedError):
            return {"_error": f"port {port} 未启动"}
        return {"_error": str(e)}
    except ConnectionRefusedError:
        return {"_error": f"port {port} 未启动"}
    except Exception as e:
        return {"_error": str(e)}

def uptime_str(sec: int) -> str:
    if sec < 60: return f"{sec}s"
    if sec < 3600: return f"{sec//60}m {sec%60}s"
    return f"{sec//3600}h {(sec%3600)//60}m"

# ── LLM 网关 ──────────────────────────────────────────

def fmt_llm(s: dict) -> list[str]:
    lines = []
    if "_error" in s:
        lines.append(f"  {bad()}  LLM {PORTS['LLM']}  挂掉了：{s['_error']}")
        return lines

    pid = s.get("pid","?")
    day = s.get("day","?")
    ry_limit = s.get("requesty_limit","?")
    ry_used  = s.get("requesty_used","?")

    lines.append(c(f"  [LLM Gateway]   PID={pid}  Day={day}", "cyan"))
    lines.append(f"  {'='*50}")
    lines.append(f"  Requesty 配额: {ry_used}/{ry_limit}  ({int(ry_used/ry_limit*100)}%)  {dim('共享 200 次/天')}")

    groups = s.get("groups", [])
    total_members = 0
    total_cooled  = 0
    total_active  = 0
    nokey_groups  = []

    for g in groups:
        name    = g.get("name","?")
        ready   = g.get("key_ready", False)
        total_m = g.get("members_total", 0)
        active  = g.get("active", 0)
        cooled  = g.get("cooled", 0)
        nokey   = g.get("nokey", 0)
        cooled_m= g.get("cooled_members", [])
        key_st  = g.get("key_stats", [])

        total_members += total_m
        total_cooled  += cooled
        total_active  += active
        if nokey:
            nokey_groups.append(name)

        ready_sym = ok() if ready else warn()
        badge = ok() if active == total_m and cooled == 0 else (warn() if cooled > 0 else bad())
        lines.append(f"  {ready_sym} {name:<18}  {badge}  members={total_m} active={active} cooled={cooled} {'NOKEY!' if nokey else ''}")

        # 冷却成员详情（最多 3 条）；兼容字符串与字典两种格式
        if cooled_m and len(lines) < 25:
            for cm in cooled_m[:3]:
                if isinstance(cm, dict):
                    model = cm.get("model", "?")
                    reason = cm.get("reason", "?")
                    left = cm.get("left_sec", 0)
                else:
                    model, reason, left = str(cm), "", 0
                lines.append(f"      {warn()} {model:<35} {reason:<20} {left}s left")

    lines.append(f"  {dim('总计')}: {total_members} 成员  active={total_active}  cooled={total_cooled}")
    if nokey_groups:
        lines.append(f"  {warn()} 无凭证组: {', '.join(nokey_groups)}")
    return lines

# ── 图片网关 ──────────────────────────────────────────

def fmt_image(s: dict) -> list[str]:
    lines = []
    if "_error" in s:
        lines.append(f"  {bad()}  图片 {PORTS['Image']}  挂掉了：{s['_error']}")
        return lines

    up    = s.get("uptime_sec", 0)
    defm  = s.get("default_model","?")
    total = s.get("total_members", 0)
    groups = s.get("groups", [])

    lines.append(c(f"  [Image Gateway]   Uptime={uptime_str(up)}", "cyan"))
    lines.append(f"  {'='*50}")
    lines.append(f"  默认模型: {defm}   成员总数: {total}")

    for g in groups:
        name   = g.get("name","?")
        avail  = g.get("members_available", 0)
        total_m= g.get("members_total", 0)
        ready  = g.get("key_ready", False)
        sym    = ok() if ready and avail == total_m else (warn() if avail < total_m else bad())
        lines.append(f"  {sym} {name:<18}  available={avail}/{total_m}  key_ready={'yes' if ready else 'no'}")

    recent = s.get("tasks_recent", [])
    if recent:
        lines.append(f"  {c('最近生成 (前3)', 'magenta')}")
        for t in recent[:3]:
            model = t.get("model","?")
            st    = t.get("status","?")
            size  = t.get("size","?")
            cost  = t.get("cost_sec","?")
            saved = ok() if t.get("saved") else warn()
            lines.append(f"      {saved} {model:<30} status={st:<10} size={size}  cost={cost}s")
    return lines

# ── 视频网关 ──────────────────────────────────────────

def fmt_video(s: dict) -> list[str]:
    lines = []
    if "_error" in s:
        lines.append(f"  {bad()}  视频 {PORTS['Video']}  挂掉了：{s['_error']}")
        return lines

    up    = s.get("uptime_sec", 0)
    defm  = s.get("default_model","?")
    total = s.get("total_members", 0)
    tasks_total = s.get("tasks_total", 0)
    tasks_by_status = s.get("tasks_by_status", {})
    key_stats = s.get("key_stats", {})
    groups = s.get("groups", [])

    lines.append(c(f"  [Video Gateway]   Uptime={uptime_str(up)}", "cyan"))
    lines.append(f"  {'='*50}")
    lines.append(f"  默认模型: {defm}   成员总数: {total}   历史任务: {tasks_total}")
    if tasks_by_status:
        lines.append(f"  当前状态分布: {tasks_by_status}")

    for g in groups:
        name   = g.get("name","?")
        avail  = g.get("members_available", 0)
        total_m= g.get("members_total", 0)
        ready  = g.get("key_ready", False)
        sym    = ok() if ready and avail == total_m else (warn() if avail < total_m else bad())
        lines.append(f"  {sym} {name:<18}  available={avail}/{total_m}  key_ready={'yes' if ready else 'no'}")

    # 关键成员统计（按成功率排序，只看最近 24h 活跃）
    if key_stats:
        ranked = sorted(key_stats.items(),
                        key=lambda kv: (kv[1].get("success",0) / max(kv[1].get("total",1),1)),
                        reverse=True)
        lines.append(f"  {c('成员统计 (成功率排序)', 'magenta')}")
        for full, st in ranked[:8]:
            group, model, cred = full.split("::", 2)
            total_req = st.get("total", 0)
            succ      = st.get("success", 0)
            rate_l    = st.get("rate_limited", 0)
            queue     = st.get("queue_full", 0)
            net_err   = st.get("network_error", 0)
            last_err  = st.get("last_error", "-")
            rate_pct = int(succ/total_req*100) if total_req else -1
            sym = ok() if rate_pct >= 80 else (warn() if rate_pct >= 0 else bad())
            rate_str = f"{rate_pct}%" if rate_pct >= 0 else "?"
            lines.append(f"  {sym} {full:<45} total={total_req:>4}  succ_rate={rate_str:>4}  last_err={last_err}")
            if queue or rate_l or net_err:
                lines.append(f"      失败明细: queue_full={queue}  rate_limited={rate_l}  net_err={net_err}")

    # ── 活跃任务（从 /v1/videos 拉真实明细）──
    try:
        with urlopen(f"http://127.0.0.1:{PORTS['Video']}/v1/videos", timeout=3) as r:
            vj = json.loads(r.read())
        tasks = vj.get("data", []) if isinstance(vj, dict) else (vj if isinstance(vj, list) else [])
    except Exception:
        tasks = []

    if tasks:
        active = [t for t in tasks if t.get("status") in ("processing", "queued")]
        done   = [t for t in tasks if t.get("status") == "completed"]
        # 活跃任务（正在处理什么）— 高亮置顶
        if active:
            lines.append(f"  {c('▶ 正在处理 (' + str(len(active)) + ')', 'magenta')}")
            for t in active[:5]:
                tid     = t.get("id","?")
                status  = t.get("status","?")
                model   = t.get("model","?")
                group   = t.get("group","?")
                prog    = t.get("progress","?")
                prompt  = (t.get("prompt") or "").replace("\n"," ")[:46]
                err     = t.get("error","")
                sym = warn() if status=="processing" else bad()
                lines.append(f"  {sym} [{tid}] {model} @ {group}  prog={prog}%")
                lines.append(f"      prompt: {prompt}{'…' if len(t.get('prompt') or '')>46 else ''}")
                if err: lines.append(f"      err: {err}")
        # 最近完成
        if done:
            lines.append(f"  {c('✓ 最近完成 (' + str(len(done)) + ')', 'green')}")
            for t in done[:3]:
                tid     = t.get("id","?")
                model   = t.get("model","?")
                group   = t.get("group","?")
                local   = t.get("local_path","")
                lines.append(f"  {ok()} [{tid}] {model} @ {group}  {'已落盘' if local else '无本地文件'}")
    return lines

# ── TTS 网关 ──────────────────────────────────────────

def fmt_tts(s: dict) -> list[str]:
    lines = []
    if "_error" in s:
        lines.append(f"  {bad()}  TTS {PORTS['TTS']}  挂掉了：{s['_error']}")
        return lines

    chain = s.get("engine_chain") or []
    defv = s.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    lines.append(c(f"  [TTS Gateway]   Port={s.get('port', PORTS['TTS'])}", "cyan"))
    lines.append(f"  {'='*50}")
    lines.append(f"  引擎链: {' -> '.join(chain) if chain else '(空)'}")
    lines.append(f"  默认音色: {defv}")
    for src in s.get("sources", []):
        state = src.get("state", "?")
        sym = ok() if state == "active" else (warn() if state == "no_key" else bad())
        model = src.get("model_override") or src.get("default_model") or "-"
        idx = src.get("chain_index")
        idx_s = str(idx) if idx is not None else "-"
        lines.append(f"  {sym} {src.get('name','?'):<18}  {state:<9} model={model:<24} chain={idx_s}")
        if state != "active" and src.get("reason"):
            lines.append(f"      {dim(src['reason'])}")
    return lines

# ── 主循环 ────────────────────────────────────────────

PORTS = {"LLM":   _eg_cfg().resolve_port("llm"),
         "Image": _eg_cfg().resolve_port("image"),
         "Video": _eg_cfg().resolve_port("video"),
         "TTS":   _eg_cfg().resolve_port("tts")}

def fmt_provider_quota() -> list[str]:
    """从 novai_quota 共享计数器读取各提供商每日免费额度."""
    lines = []
    lines.append(c("  [提供商每日免费额度]", "magenta"))
    try:
        import novai_quota as NQ
        s = NQ.summary()
        for bucket, label in (("text_image", "NovAI 文本+图片(共享)"),
                              ("video", "NovAI 视频"),
                              ("freetheai", "FreeTheAI 文本")):
            if bucket not in s:
                continue
            used = s[bucket]["used"]; limit = s[bucket]["limit"]
            ratio = used / limit if limit else 0
            bar = "█" * used + "░" * max(0, limit - used)
            sym = ok() if used < limit else bad()
            pct = f"{ratio*100:.0f}%"
            lines.append(f"    {sym} {label:<22} {used:>2}/{limit}  {bar}  {pct}")
        if s.get("day"):
            lines.append(dim(f"    重置日: {s['day']} (本地时间, 每日 0 点自动清零)"))
    except Exception as e:
        lines.append(c(f"    (无法读取 novai-daily.json: {e})", "red"))
    return lines

def header():
    t = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(c(f"\n{'='*60}", "white"))
    print(c(f"  Gateway Monitor   {t}", "bold"))
    print(c(f"{'='*60}", "white"))

def refresh(once=False):
    header()
    all_ok = True
    data   = {}
    for name, port in PORTS.items():
        data[name] = get_status(port)
        if "_error" in data[name]:
            all_ok = False
    if not all_ok:
        print(c("  ⚠️  有网关挂掉了，请检查","yellow"))

    # LLM
    print("\n" + "\n".join(fmt_llm(data["LLM"])))

    # Image
    print("\n" + "\n".join(fmt_image(data["Image"])))

    # Video
    print("\n" + "\n".join(fmt_video(data["Video"])))

    # TTS
    print("\n" + "\n".join(fmt_tts(data["TTS"])))

    # 提供商每日免费额度
    print("\n" + "\n".join(fmt_provider_quota()))

    print(c(f"\n{'─'*60}", "white"))
    print(dim("按 Ctrl+C 退出"))
    if not once:
        print(dim(f"下次刷新: 5 秒后"))

    return data

def main():
    parser = argparse.ArgumentParser(description="四网关实时状态监控")
    parser.add_argument("--once", action="store_true", help="单次快照，不循环")
    parser.add_argument("--json", action="store_true", help="输出 JSON 格式")
    args = parser.parse_args()

    if args.json:
        data = refresh(once=True)
        out  = {name: data[name] for name in PORTS}
        try:
            import novai_quota as NQ
            out["provider_quota"] = NQ.summary()
        except Exception:
            pass
        print(json.dumps(out, ensure_ascii=False, indent=2))
        return

    try:
        while True:
            refresh(once=args.once)
            if args.once:
                break
            time.sleep(5)
    except KeyboardInterrupt:
        print("\n" + c("监控已停止", "yellow"))
        sys.exit(0)

if __name__ == "__main__":
    main()
