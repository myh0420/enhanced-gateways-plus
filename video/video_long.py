# -*- coding: utf-8 -*-
"""
video_long.py -- 长视频编排 (borrowed from ai-drama-pipeline METHOD.md §3)

端点:  POST /v1/videos/long   -> 立即返回 {id, status:"queued"}
       GET  /v1/videos/long?job_id=xxx -> 轮询进度

流程:  拆分镜 -> 逐段复用现有 submit_video + 后台 poll_worker 异步生成
       -> 全段完成 -> ffmpeg 本地拼接。

续接双策略 (用户选定"两者都要"):
  * 本地 ffmpeg 拼接 (主, 厂商无关): 各段共享 reference_images + style_prefix 保一致;
    crossfade>0 用 xfade+acrossfade, =0 用 concat 硬切(无损)。
  * 上游 chain_video (支持厂商): 第 i>0 段 reference_videos = 上一段上游成片 URL
    (对应 METHOD.md 的官方延长机制, 连续性最强)。

依赖注入: 为避免与 video-gateway.py 循环 import, submit_video / get_task / CFG / log
均由调用方(handle_long 的调用者)注入。本模块只依赖标准库 + gw_core(下载/路径)。
"""
import os
import sys
import time
import json
import uuid
import subprocess
import threading

_HERE = os.path.dirname(os.path.abspath(__file__))
_SHARED = os.path.abspath(os.path.join(_HERE, "..", "shared"))
if _SHARED not in sys.path:
    sys.path.insert(0, _SHARED)
import gw_core

# 长片任务表: job_id -> job 状态字典
JOBS = {}
JOBS_LOCK = threading.Lock()

# ffmpeg 二进制: 系统已存在 OpenMontage 自带的那一份
DEFAULT_FFMPEG = os.path.abspath(os.path.join(_HERE, "..", "..", "OpenMontage", "tools", "ffmpeg", "ffmpeg"))


def _ffmpeg_path(cfg):
    return ((cfg or {}).get("ffmpeg_path")
            or os.environ.get("WB_FFMPEG")
            or DEFAULT_FFMPEG)


# ---------------------------------------------------------------- 拆分镜
def _norm_segments(payload, cfg):
    """把请求拆成逐段 payload 列表。

    优先 shots[] (每段可单独设 prompt/seconds/resolution/aspect_ratio/model/group);
    否则按 target_seconds / segment_seconds 等分, 每段时长夹到模型 seconds 范围
    (默认 [4,12])。
    """
    shots = payload.get("shots")
    if isinstance(shots, list) and shots:
        segs = []
        for s in shots:
            if not isinstance(s, dict):
                continue
            segs.append({
                "prompt": s.get("prompt", ""),
                "seconds": s.get("seconds"),
                "resolution": s.get("resolution") or payload.get("resolution"),
                "aspect_ratio": s.get("aspect_ratio") or payload.get("aspect_ratio"),
                "model": s.get("model") or payload.get("model"),
                "group": s.get("group") or payload.get("group"),
            })
        if segs:
            return segs

    target = int(payload.get("target_seconds") or payload.get("duration") or 30)
    seg = int(payload.get("segment_seconds") or 10)
    model = payload.get("model")

    # 取得该模型 seconds 范围
    smin, smax = 4, 12
    if model:
        for g in (cfg or {}).get("groups", []):
            for m in g.get("members", []):
                if m.get("model") == model:
                    rng = m.get("seconds") or {}
                    try:
                        smin = int(rng.get("min", 4))
                        smax = int(rng.get("max", 12))
                    except Exception:
                        pass
                    break
    seg = max(smin, min(seg, smax))
    n = max(1, -(-target // seg))  # 向上取整
    base_prompt = payload.get("prompt", "")
    segs = []
    for _ in range(n):
        segs.append({
            "prompt": base_prompt,
            "seconds": seg,
            "resolution": payload.get("resolution"),
            "aspect_ratio": payload.get("aspect_ratio"),
            "model": model,
            "group": payload.get("group"),
        })
    return segs


# ---------------------------------------------------------------- 等待单段完成
def _wait_task(get_task, tid, timeout):
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            t = get_task(tid)
        except Exception:
            t = None
        if t and t.get("status") in ("completed", "failed"):
            return t
        last = t
        time.sleep(3)
    return last


# ---------------------------------------------------------------- ffmpeg 拼接
def _stitch(paths, durations, out_path, crossfade, ffmpeg, log):
    """paths: 各段本地文件路径; durations: 各段名义时长(秒, 用于 xfade offset 估算)。"""
    os.makedirs(os.path.dirname(out_path), exist_ok=True)
    if len(paths) == 1:
        import shutil
        shutil.copy(paths[0], out_path)
        return True, ""

    if not crossfade or crossfade <= 0:
        # concat demuxer 硬切 (无损 copy, 最快)
        list_file = out_path + ".concat.txt"
        with open(list_file, "w", encoding="utf-8") as f:
            for p in paths:
                f.write("file '%s'\n" % os.path.abspath(p).replace("\\", "/"))
        cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0",
               "-i", list_file, "-c", "copy", out_path]
        ok, err = _run(cmd, log)
        if ok:
            return True, ""
        # copy 失败(码流不一致) -> 回退重编码
        cmd = [ffmpeg, "-y", "-f", "concat", "-safe", "0",
               "-i", list_file, "-c:v", "libx264", "-c:a", "aac", out_path]
        return _run(cmd, log)

    # crossfade 交叉淡化 (重编码; 为避免音轨不一致, 视频 xfade + 丢弃音轨)
    cf = float(crossfade)
    n = len(paths)
    cmd = [ffmpeg, "-y"]
    for p in paths:
        cmd += ["-i", p]

    # 视频链
    vfilter = ""
    offsets = []
    cum = 0.0
    for i in range(1, n):
        cum += float(durations[i - 1])
        offsets.append(max(0.0, cum - i * cf))
    prev = "[0:v]"
    for i in range(1, n):
        outlabel = "[v%d]" % i if i < n - 1 else "[v]"
        vfilter += "%s[%d:v]xfade=transition=fade:duration=%.2f:offset=%.2f%s" % (
            prev, i, cf, offsets[i - 1], outlabel)
        if i < n - 1:
            vfilter += ";"
        prev = outlabel
    cmd += ["-filter_complex", vfilter, "-map", "[v]", "-an",
            "-c:v", "libx264", out_path]
    return _run(cmd, log)


def _run(cmd, log):
    try:
        if log:
            log("ffmpeg: %s", " ".join(cmd))
        r = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                           timeout=600)
        if r.returncode == 0:
            return True, ""
        return False, (r.stderr or b"").decode("utf-8", "replace")[:500]
    except Exception as e:
        return False, str(e)


# ---------------------------------------------------------------- 编排主流程
def _run_job(job_id, payload, deps):
    submit_video = deps["submit_video"]
    get_task = deps["get_task"]
    CFG = deps["CFG"]
    log = deps["log"]

    job = JOBS.get(job_id)
    if job is None:
        return

    try:
        segs = _norm_segments(payload, CFG)
        job["total"] = len(segs)
        job["status"] = "processing"

        chain = bool(payload.get("chain_video"))
        global_ref_imgs = payload.get("reference_images")
        global_style = payload.get("style_prefix")
        global_res = payload.get("resolution")
        global_ar = payload.get("aspect_ratio")
        global_neg = payload.get("negative_prompt")
        global_audio = payload.get("enable_audio")

        prev_url = None  # 上一段上游成片 URL (chain_video 用)
        seg_results = []

        for i, seg in enumerate(segs):
            if job.get("cancelled"):
                job["status"] = "cancelled"
                return
            sp = dict(seg)
            if global_ref_imgs is not None:
                sp["reference_images"] = global_ref_imgs
            if global_style:
                sp["style_prefix"] = global_style
            if global_res:
                sp["resolution"] = global_res
            if global_ar:
                sp["aspect_ratio"] = global_ar
            if global_neg:
                sp["negative_prompt"] = global_neg
            if global_audio is not None:
                sp["audio"] = global_audio
            if chain and prev_url:
                sp["reference_videos"] = [{"video_url": prev_url}]

            status, resp, task = submit_video(sp)
            if status != 202 or not task:
                job["status"] = "failed"
                job["error"] = "segment %d submit failed: %s" % (i, status)
                job["detail"] = resp
                return
            tid = task["id"]
            t = _wait_task(get_task, tid, int(CFG.get("task_max_wait_sec", 600)))
            if not t or t.get("status") != "completed":
                job["status"] = "failed"
                job["error"] = "segment %d (task %s) not completed: %s" % (
                    i, tid, (t or {}).get("status"))
                job["detail"] = t
                return
            local_path = t.get("local_path")
            if not local_path or not os.path.isfile(local_path):
                job["status"] = "failed"
                job["error"] = "segment %d missing local file" % i
                return
            prev_url = t.get("url")  # 上游 URL 用于 chain_video
            seg_results.append({
                "tid": tid,
                "local_path": local_path,
                "url": prev_url,
                "seconds": float((t.get("params") or {}).get("seconds") or seg.get("seconds") or 5),
            })
            job["done"] = i + 1
            job["progress"] = int((i + 1) * 100 / len(segs))

        # 拼接
        job["status"] = "stitching"
        out_dir = os.path.join(
            CFG.get("output_dir") or gw_core.path_of("outputs", "videos"),
            "longvideo")
        os.makedirs(out_dir, exist_ok=True)
        out_path = os.path.join(out_dir, "long_%s.mp4" % job_id)
        cf = float(payload.get("crossfade") or 0)
        ok, err = _stitch([s["local_path"] for s in seg_results],
                          [s["seconds"] for s in seg_results],
                          out_path, cf, _ffmpeg_path(CFG), log)
        if not ok:
            job["status"] = "failed"
            job["error"] = "stitch failed: %s" % err
            return
        rel = "longvideo/long_%s.mp4" % job_id
        host = CFG.get("host", "127.0.0.1")
        port = CFG.get("port", 8799)
        job["status"] = "completed"
        job["progress"] = 100
        job["file"] = "long_%s.mp4" % job_id
        job["local_path"] = out_path
        job["url"] = "http://%s:%s/longvideo/%s" % (host, port, job["file"])
        job["segments"] = len(seg_results)
    except Exception as e:
        job["status"] = "failed"
        job["error"] = "exception: %s" % e


def handle_long(payload, submit_video, get_task, CFG, log):
    """入口: 校验 + 建 job + 起后台线程。返回 (http_status, dict)。"""
    if not isinstance(payload, dict):
        return 400, {"error": {"message": "请求体必须是 JSON 对象"}}
    if not (payload.get("prompt") or payload.get("shots")):
        return 400, {"error": {"message": "缺少必填参数 prompt 或 shots"}}

    job_id = "vl_" + uuid.uuid4().hex[:16]
    with JOBS_LOCK:
        JOBS[job_id] = {
            "id": job_id,
            "status": "queued",
            "progress": 0,
            "done": 0,
            "total": 0,
            "segments": 0,
            "created_at": int(time.time()),
            "error": None,
            "detail": None,
            "file": None,
            "url": None,
            "local_path": None,
        }
    deps = {"submit_video": submit_video, "get_task": get_task,
            "CFG": CFG, "log": log}
    t = threading.Thread(target=_run_job, args=(job_id, payload, deps),
                         daemon=True)
    t.start()
    return 202, {"id": job_id, "status": "queued",
                 "endpoints": {"progress": "GET /v1/videos/long?job_id=%s" % job_id}}


def job_status(job_id):
    with JOBS_LOCK:
        if not job_id:
            # 列出所有 job (摘要)
            return {"object": "list",
                    "data": [{k: v for k, v in j.items()
                              if k not in ("detail",)} for j in JOBS.values()]}
        j = JOBS.get(job_id)
        if not j:
            return {"error": {"message": "长片任务不存在: %s" % job_id}}
        return {k: v for k, v in j.items() if k != "detail"}
