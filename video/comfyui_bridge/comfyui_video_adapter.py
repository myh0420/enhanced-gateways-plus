# -*- coding: utf-8 -*-
"""
ComfyUI (Wan2.1-VACE) -> 视频网关适配服务  (端口 8199)

为什么需要它：
  视频网关假设上游是「POST 提交拿 id -> GET 轮询 -> 返回 mp4 URL -> 网关下载」，
  ComfyUI 实际是「POST /prompt 提交 API 工作流 -> /history 取帧序列 -> 自行合成 mp4」。
  加这一层把后者伪装成前者，网关 video-config.json 只加一个组即可，零源码改动。

对外协议（与 video-gateway.py 的契约对齐）：
  POST /v1/videos/generations    -> {"id": tid, "task_status": "PROCESSING"}
  GET  /v1/async-result/{tid}    -> {"task_status": "PROCESSING"}
                                   {"task_status": "SUCCESS",
                                    "video_result": [{"url": "http://127.0.0.1:8199/files/xx.mp4"}]}
                                   {"task_status": "FAIL", "error": "..."}
  GET  /files/{name}.mp4         -> mp4 二进制
  GET  /healthz                  -> 运行状态

启动：用 ComfyUI 的 venv python（含 cv2 / PIL），不要用系统 python。
  <comfyui_root>/venv/Scripts/python.exe comfyui_video_adapter.py
"""

import base64
import json
import os
import re
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8199
COMFY = "http://127.0.0.1:8188"

# Resolve ComfyUI root: prefer env var > scan common locations
def _find_comfy_root():
    env = os.environ.get("COMFYUI_ROOT")
    if env and os.path.isdir(env):
        return env
    # Try relative paths from this script's location (works on Windows natively)
    script_dir = Path(__file__).resolve().parent
    candidates = [
        script_dir / "../../..",   # bridge → video → gateways
        script_dir / "../../../..", # bridge → video → gateways → AI
        script_dir / "../../../../..", # bridge → ... → user home
    ]
    for c in candidates:
        p = c.resolve() / "comfyui"
        if p.exists() and (p / "venv").exists():
            return str(p)
    return str(script_dir.parent.parent.parent / "comfyui")  # fallback

COMFY_ROOT = Path(_find_comfy_root())
COMFY_INPUT = COMFY_ROOT / "input"
COMFY_OUTPUT = COMFY_ROOT / "output"
OUT_DIR = Path(__file__).parent / "outputs"
LOG_PATH = Path(__file__).parent / "adapter.log"

MODEL_GGUF = "Wan2.1_T2V_1.3B_SelfForcing_DMD_VACE-Q4_K_M.gguf"
MODEL_VAE = "wan_2.1_vae.safetensors"
MODEL_T5 = "umt5_xxl_fp8_e4m3fn_scaled.safetensors"
DEFAULT_REF = "ref_grid.png"
FRAME_PREFIX = "GW_ComfyUI_Wan"

# 6GB 显存安全上限；请求里的 720P/1080P 一律钳到这里
MAX_W, MAX_H = 832, 480
MIN_FRAMES, MAX_FRAMES = 29, 49
FPS = 8  # 合成 mp4 的帧率（Wan 原始 16fps，8fps 更接近分镜节奏，可改）

# 绝对禁用代理：本机 127.0.0.1 请求被 HTTP_PROXY 抢走会直接失败
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))

TASKS = {}
TASKS_LOCK = threading.Lock()
# GTX 1060 6GB 只能串行跑一个采样；网关并发派单时在此排队，避免 OOM
RUN_LOCK = threading.Semaphore(1)


def log(msg, *a):
    line = time.strftime("[%H:%M:%S] ") + (msg % a if a else msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def comfy_request(path, payload=None, timeout=60):
    url = COMFY + path
    if payload is None:
        req = urllib.request.Request(url, method="GET")
    else:
        req = urllib.request.Request(
            url, data=json.dumps(payload).encode("utf-8"), method="POST",
            headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8", errors="replace")) if raw else {}


def set_task(tid, **kw):
    with TASKS_LOCK:
        TASKS.setdefault(tid, {}).update(kw)


def get_task(tid):
    with TASKS_LOCK:
        return dict(TASKS.get(tid, {}))


# ------------------------------------------------------------------ 参数映射

def video_params(body):
    """把网关归一化后的参数映射到 6GB 显存能承受的 Wan 设置。"""
    prompt = str(body.get("prompt") or "").strip() or "cinematic film still, subtle motion"
    negative = str(body.get("negative_prompt") or
                   "blurry, low quality, distorted, text, watermark, cartoon")

    # aspect_ratio: 网关会传 "16:9" / "9:16" / "1:1"
    ar = str(body.get("aspect_ratio") or "16:9")
    w, h = (480, 832) if ar == "9:16" else ((640, 640) if ar == "1:1" else (832, 480))

    # seconds -> frames，Wan 要求 (frames-1) % 4 == 0
    try:
        secs = float(body.get("seconds") or 5)
    except (TypeError, ValueError):
        secs = 5
    frames = int(round(secs * FPS)) + 1
    frames = max(MIN_FRAMES, min(MAX_FRAMES, frames))
    frames = (frames - 1) // 4 * 4 + 1

    try:
        seed = int(body.get("seed") or 42)
    except (TypeError, ValueError):
        seed = 42

    return prompt, negative, w, h, frames, seed


def resolve_ref_image(body, tid):
    """请求带 image(base64/dataURL/本地路径) 就用它，否则用预生成的 N 张参考图网格。"""
    img = body.get("image") or body.get("image_url")
    if not img:
        return DEFAULT_REF
    try:
        s = str(img)
        if s.startswith("data:"):
            s = s.split(",", 1)[1]
        if s.startswith(("http://", "https://")):
            data = OPENER.open(urllib.request.Request(s), timeout=30).read()
        elif os.path.isfile(s):
            data = Path(s).read_bytes()
        else:
            data = base64.b64decode(s)
        if not data:
            raise ValueError("空图片数据")
        name = f"gw_ref_{tid[:8]}.png"
        COMFY_INPUT.mkdir(parents=True, exist_ok=True)
        (COMFY_INPUT / name).write_bytes(data)
        return name
    except Exception as e:
        log("参考图解析失败(%s)，回退到 %s", e, DEFAULT_REF)
        return DEFAULT_REF


def build_api_workflow(body, tid):
    """构造 ComfyUI /prompt 需要的 API 格式（不是 UI 格式！）。

    节点输入名已通过 GET /object_info/<node> 在 ComfyUI 0.33.0 上逐个核对。
    """
    prompt, negative, w, h, frames, seed = video_params(body)
    ref = resolve_ref_image(body, tid)
    prefix = f"{FRAME_PREFIX}_{tid[:8]}"

    return {
        "1": {"class_type": "WanVideoModelLoader", "inputs": {
            "model": MODEL_GGUF, "base_precision": "fp16",
            "quantization": "disabled", "load_device": "offload_device",
            "attention_mode": "sdpa"}},
        "2": {"class_type": "WanVideoVAELoader", "inputs": {
            "model_name": MODEL_VAE, "precision": "fp16"}},
        "3": {"class_type": "CLIPLoader", "inputs": {
            "clip_name": MODEL_T5, "type": "wan"}},
        "4": {"class_type": "CLIPTextEncode", "inputs": {
            "text": prompt, "clip": ["3", 0]}},
        "5": {"class_type": "CLIPTextEncode", "inputs": {
            "text": negative, "clip": ["3", 0]}},
        "6": {"class_type": "WanVideoTextEmbedBridge", "inputs": {
            "positive": ["4", 0], "negative": ["5", 0]}},
        "7": {"class_type": "LoadImage", "inputs": {"image": ref}},
        "8": {"class_type": "WanVideoVACEEncode", "inputs": {
            "vae": ["2", 0], "ref_images": ["7", 0],
            "width": w, "height": h, "num_frames": frames,
            "strength": 1.0, "vace_start_percent": 0.0,
            "vace_end_percent": 1.0, "tiled_vae": True}},
        "9": {"class_type": "WanVideoSampler", "inputs": {
            "model": ["1", 0], "image_embeds": ["8", 0], "text_embeds": ["6", 0],
            "steps": 8, "cfg": 1.0, "shift": 5.0, "seed": seed,
            "force_offload": True, "scheduler": "unipc", "riflex_freq_index": 0}},
        "10": {"class_type": "WanVideoDecode", "inputs": {
            "vae": ["2", 0], "samples": ["9", 0],
            "enable_vae_tiling": True, "tile_x": 272, "tile_y": 272,
            "tile_stride_x": 144, "tile_stride_y": 128}},
        "11": {"class_type": "SaveImage", "inputs": {
            "images": ["10", 0], "filename_prefix": prefix}},
    }, (w, h, frames, ref)


# ------------------------------------------------------------------ 任务执行

def natural_key(p: Path):
    n = re.findall(r"\d+", p.stem)
    return (int(n[-1]) if n else 0, p.name)


def frames_to_mp4(tid, prefix):
    """把 SaveImage 的帧序列合成 mp4，返回文件名。"""
    import cv2
    frames = sorted(
        [p for p in COMFY_OUTPUT.iterdir()
         if p.is_file() and p.suffix.lower() in {".png", ".jpg"}
         and p.name.startswith(prefix)], key=natural_key)
    if not frames:
        raise RuntimeError(f"没有找到帧图片 (prefix={prefix})")

    first = cv2.imread(str(frames[0]))
    if first is None:
        raise RuntimeError(f"首帧读取失败 {frames[0]}")
    h, w = first.shape[:2]
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    name = f"{tid[:8]}.mp4"
    dest = OUT_DIR / name
    writer = cv2.VideoWriter(str(dest), cv2.VideoWriter_fourcc(*"mp4v"), FPS, (w, h))
    if not writer.isOpened():
        raise RuntimeError("cv2.VideoWriter 打不开")
    ok = 0
    for p in frames:
        im = cv2.imread(str(p))
        if im is None:
            continue
        if im.shape[:2] != (h, w):
            im = cv2.resize(im, (w, h))
        writer.write(im)
        ok += 1
    writer.release()
    if ok == 0:
        raise RuntimeError("没有任何可写帧")
    log("合成完成 %s: %d 帧 %dx%d -> %s", tid[:8], ok, w, h, dest)
    return name


def run_task(tid, body):
    if not RUN_LOCK.acquire(blocking=True, timeout=3500):
        set_task(tid, status="fail", error="排队超时：前面有任务仍在生成", detail="failed")
        log("任务 %s 排队超时（6GB 显存串行执行）", tid[:8])
        return
    try:
        wf, (w, h, frames, ref) = build_api_workflow(body, tid)
        log("任务 %s 提交 ComfyUI: %dx%d %d帧 参考图=%s", tid[:8], w, h, frames, ref)
        set_task(tid, status="running", detail="submitting")

        res = comfy_request("/prompt", {"prompt": wf, "client_id": f"gw-{tid[:8]}"}, timeout=60)
        pid = res.get("prompt_id")
        if res.get("node_errors"):
            raise RuntimeError(f"工作流节点错误: {str(res['node_errors'])[:300]}")
        if not pid:
            raise RuntimeError(f"ComfyUI 未返回 prompt_id: {str(res)[:300]}")
        set_task(tid, prompt_id=pid, detail="generating")
        log("任务 %s -> prompt_id=%s，开始轮询 /history", tid[:8], pid)

        prefix = f"{FRAME_PREFIX}_{tid[:8]}"
        deadline = time.time() + 3600
        while time.time() < deadline:
            hist = comfy_request("/history/" + urllib.parse.quote(pid), timeout=30)
            entry = hist.get(pid)
            if entry:
                st = entry.get("status") or {}
                outputs = entry.get("outputs") or {}
                if outputs:
                    # 确认有 SaveImage 输出
                    got = any(
                        isinstance(v, dict) and "images" in v
                        for v in outputs.values())
                    if got:
                        name = frames_to_mp4(tid, prefix)
                        set_task(tid, status="success", file=name, detail="done")
                        log("任务 %s 完成", tid[:8])
                        return
                if st.get("status_str") == "error":
                    raise RuntimeError(f"ComfyUI 执行报错: {str(st)[:300]}")
            time.sleep(3)
        raise RuntimeError("等待 ComfyUI 出帧超时 (3600s)")

    except Exception as e:
        log("任务 %s 失败: %s\n%s", tid[:8], e, traceback.format_exc()[-800:])
        set_task(tid, status="fail", error=str(e), detail="failed")
    finally:
        RUN_LOCK.release()


# ------------------------------------------------------------------ HTTP 服务

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *a):
        log("HTTP " + fmt % a)

    def _send(self, code, obj=None, raw=None, ctype="application/json"):
        if raw is None:
            raw = json.dumps(obj or {}, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Access-Control-Allow-Origin", "*")
        self.end_headers()
        try:
            self.wfile.write(raw)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path

        if path == "/healthz":
            comfy = "unknown"
            try:
                comfy_request("/system_stats", timeout=5)
                comfy = "ok"
            except Exception as e:
                comfy = f"error: {e}"
            return self._send(200, {"ok": True, "comfyui_8188": comfy,
                                    "tasks": len(TASKS), "port": PORT})

        if path.startswith("/v1/async-result/"):
            tid = path.rsplit("/", 1)[-1]
            t = get_task(tid)
            if not t:
                return self._send(404, {"task_status": "FAIL", "error": "unknown task"})
            st = t.get("status")
            if st == "success":
                url = f"http://{HOST}:{PORT}/files/{t['file']}"
                return self._send(200, {"task_status": "SUCCESS",
                                        "video_result": [{"url": url}],
                                        "id": tid})
            if st == "fail":
                return self._send(200, {"task_status": "FAIL",
                                        "error": t.get("error", "failed"), "id": tid})
            return self._send(200, {"task_status": "PROCESSING", "id": tid,
                                    "detail": t.get("detail", "")})

        if path.startswith("/files/"):
            name = os.path.basename(path)
            f = OUT_DIR / name
            if not f.is_file() or f.suffix.lower() != ".mp4":
                return self._send(404, {"error": "not found"})
            return self._send(200, raw=f.read_bytes(), ctype="video/mp4")

        return self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        if not path.endswith("/videos/generations"):
            return self._send(404, {"error": "not found"})
        try:
            n = int(self.headers.get("Content-Length") or 0)
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception as e:
            return self._send(400, {"error": f"bad json: {e}"})

        tid = uuid.uuid4().hex[:16]
        set_task(tid, status="queued", detail="queued", created=int(time.time()))
        threading.Thread(target=run_task, args=(tid, body), daemon=True).start()
        log("收到提交 task=%s model=%s prompt=%s", tid[:8],
            body.get("model"), str(body.get("prompt", ""))[:60])
        # 注意：不要返回 url，否则网关会立刻尝试下载（此时还没生成好）
        return self._send(200, {"id": tid, "task_status": "PROCESSING"})


def main():
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    log("=" * 60)
    log("ComfyUI 视频适配服务启动 http://%s:%d", HOST, PORT)
    log("ComfyUI 上游: %s | 输出目录: %s", COMFY, OUT_DIR)
    try:
        comfy_request("/system_stats", timeout=5)
        log("ComfyUI 8188 连通 OK")
    except Exception as e:
        log("[警告] ComfyUI 8188 当前连不上: %s（可稍后启动，任务提交会失败）", e)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    log("等待视频网关请求 ...")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
