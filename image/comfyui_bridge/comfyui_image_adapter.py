# -*- coding: utf-8 -*-
"""
ComfyUI -> image gateway thin adapter (port 8198) - img2img enabled

Why:
  image-gateway.py's kind="comfyui" branch speaks AUTOMATIC1111's SD WebUI API:
      POST /sdapi/v1/txt2img  ->  {"images": [b64_png, ...]}
  ComfyUI does NOT expose that endpoint (GET -> 404, POST -> 405 on the static
  handler). ComfyUI's real API is an asynchronous API-format workflow:
      POST /prompt -> GET /history/{id} -> GET /view?...  (PNG bytes)

  This adapter accepts the A1111-shaped request SYNCHRONOUSLY, drives the
  ComfyUI workflow internally, and returns the A1111-shaped JSON response.
  image-config.json only needs base_url pointed from 8188 to 8198.
  Gateway source code: ONE small change (forward image/strength fields).

Supports both txt2img (latent start from empty) and img2img (LoadImage + denoise):
  - Single ref image: "image": "<KEY:data:...>" or base64 string
  - Multi-ref: "image": ["data:...","data:..."] aggregated by gateway pack_img2img

Workflow inputs verified against GET /object_info on ComfyUI 0.33.0:
  CheckpointLoaderSimple : ckpt_name
  CLIPTextEncode         : text, clip
  LoadImage              : image (filename relative to input/ dir)
  EmptyLatentImage       : width, height, batch_size
  KSampler               : model, seed, steps, cfg, sampler_name, scheduler,
                           positive, negative, latent_image, denoise
  VAEDecode              : samples, vae
  PreviewImage           : images    <-- for multi-ref, one preview per ref
  SaveImage              : images, filename_prefix  <-- REQUIRED

Run with ComfyUI's venv python:
  <comfyui_root>/venv/Scripts/python.exe comfyui_image_adapter.py
"""

import base64
import json
import os
import random
import threading
import time
import traceback
import urllib.parse
import urllib.request
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

HOST = "127.0.0.1"
PORT = 8198
COMFY = "http://127.0.0.1:8188"
LOG_PATH = Path(__file__).parent / "image_adapter.log"

# GTX 1060 6GB (Pascal, lowvram). Clamp hard: SDXL at 1024x1024 will OOM.
MAX_SIDE = 768
DEFAULT_SIDE = 512
MAX_STEPS = 20
DEFAULT_STEPS = 12
MAX_BATCH = 1
POLL_INTERVAL = 3.0
HIST_TIMEOUT = 8
PREFIX = "GW_Image_"
# Resolve ComfyUI root: prefer env var > scan common locations
def _find_comfy_root():
    env = os.environ.get("COMFYUI_ROOT")
    if env and os.path.isdir(env):
        return env
    # Try relative paths from this script's location (works on Windows natively)
    script_dir = Path(__file__).resolve().parent
    candidates = [
        script_dir / "../../..",   # bridge → image → gateways
        script_dir / "../../../..", # bridge → image → gateways → AI
        script_dir / "../../../../..", # bridge → ... → user home
    ]
    for c in candidates:
        p = c.resolve() / "comfyui"
        if p.exists() and (p / "venv").exists():
            return str(p)
    return str(script_dir.parent.parent.parent / "comfyui")  # fallback

IMG_INPUT_DIR = Path(_find_comfy_root()) / "input"
# ComfyUI can be unresponsive while sampling on a 6GB card: one /history
# timeout must NOT abort the whole job. Keep MAX_WAIT < gateway timeout.
MAX_WAIT_SEC = int(os.environ.get("IMAGE_ADAPTER_MAX_WAIT", "600"))

# absolute no-proxy: HTTP_PROXY on this box would hijack every local hop
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
# only one sampling job at a time on 6GB
RUN_LOCK = threading.Lock()

SAMPLER_ALIAS = {
    "euler a": "euler_ancestral",
    "euler": "euler",
    "dpm++ 2m": "dpmpp_2m",
    "dpm++ 2m karras": "dpmpp_2m",
    "dpm++ sde": "dpmpp_sde",
    "ddim": "ddim",
    "lms": "lms",
    "heun": "heun",
}


def log(msg, *a):
    line = time.strftime("[%H:%M:%S] ") + (msg % a if a else msg)
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def comfy_get_bytes(path, timeout=30):
    req = urllib.request.Request(COMFY + path, method="GET")
    with OPENER.open(req, timeout=timeout) as r:
        return r.read()


def comfy_get_json(path, timeout=30):
    raw = comfy_get_bytes(path, timeout)
    return json.loads(raw.decode("utf-8", errors="replace")) if raw else {}


def comfy_post_json(path, payload, timeout=30):
    req = urllib.request.Request(
        COMFY + path,
        data=json.dumps(payload).encode("utf-8"),
        method="POST",
        headers={"Content-Type": "application/json"})
    with OPENER.open(req, timeout=timeout) as r:
        raw = r.read()
    return json.loads(raw.decode("utf-8", errors="replace")) if raw else {}


def get_checkpoint():
    """Never hardcode: query actual available checkpoints."""
    info = comfy_get_json("/object_info/CheckpointLoaderSimple")
    names = info["CheckpointLoaderSimple"]["input"]["required"]["ckpt_name"][0]
    if not names:
        raise RuntimeError("ComfyUI has no checkpoint in models/checkpoints")
    return names[0]


def get_samplers():
    try:
        info = comfy_get_json("/object_info/KSampler")
        return list(info["KSampler"]["input"]["required"]["sampler_name"][0])
    except Exception:
        return []


def clamp_side(v, default=DEFAULT_SIDE):
    try:
        n = int(v)
    except Exception:
        n = default
    n = max(256, min(MAX_SIDE, n))
    return n - (n % 8)          # latent dims must be multiples of 8


def resolve_ref_image(p, tid, idx):
    """Parse a single ref image from the request. Returns filename or None."""
    raw = p.get("image")
    if raw is None:
        return None
    # Accept first item of array (gateway already aggregates into list)
    if isinstance(raw, list):
        raw = raw[idx] if idx < len(raw) else raw[0]
    if not raw:
        return None
    try:
        s = str(raw)
        if s.startswith("data:"):
            s = s.split(",", 1)[1]
        if s.startswith(("http://", "https://")):
            data = OPENER.open(urllib.request.Request(s), timeout=30).read()
        elif os.path.isfile(s):
            data = Path(s).read_bytes()
        else:
            data = base64.b64decode(s)
        if not data:
            raise ValueError("empty image data")
        name = f"gw_ref_{tid[:8]}_{idx}.png"
        IMG_INPUT_DIR.mkdir(parents=True, exist_ok=True)
        (IMG_INPUT_DIR / name).write_bytes(data)
        return name
    except Exception as e:
        log("[warn] ref image #%d parse failed (%s)", idx, e)
        return None


def build_workflow(p, ckpt, valid_samplers, tid=None):
    """Build ComfyUI workflow: txt2img OR img2img based on presence of 'image'.

    Returns (workflow_dict, info_dict) where info includes ref_count.
    """
    w = clamp_side(p.get("width"))
    h = clamp_side(p.get("height"))
    try:
        steps = max(4, min(MAX_STEPS, int(p.get("steps") or DEFAULT_STEPS)))
    except Exception:
        steps = DEFAULT_STEPS
    try:
        cfg = float(p.get("cfg_scale") or 7.0)
    except Exception:
        cfg = 7.0
    try:
        seed = int(p.get("seed") or -1)
    except Exception:
        seed = -1
    if seed < 0:
        seed = random.randint(1, 2 ** 31 - 1)
    try:
        batch = max(1, min(MAX_BATCH, int(p.get("batch_size") or 1)))
    except Exception:
        batch = 1

    raw_sampler = str(p.get("sampler_name") or "euler_ancestral")
    sampler = SAMPLER_ALIAS.get(raw_sampler.lower(), raw_sampler)
    if valid_samplers and sampler not in valid_samplers:
        log("[warn] sampler %r invalid on this ComfyUI, fallback euler_ancestral", sampler)
        sampler = "euler_ancestral" if "euler_ancestral" in valid_samplers else valid_samplers[0]

    scheduler = str(p.get("scheduler") or "normal")
    if scheduler == "karras" or "karras" in raw_sampler.lower():
        scheduler = "karras"

    prompt_text = str(p.get("prompt") or "")
    negative = str(p.get("negative_prompt") or "")

    # ---- img2img detection ----
    # strength in A1111 is 0..1 denoise; 1.0 = full txt2img, lower = more ref influence
    strength_raw = p.get("strength")
    if strength_raw is not None:
        try:
            denoise = float(strength_raw)
            denoise = max(0.01, min(1.0, denoise))
        except Exception:
            denoise = 0.8
    else:
        denoise = 1.0  # default: pure txt2img

    # Parse references
    tid = tid or ""
    ref_files = []
    for i in range(8):  # up to 8 refs
        rf = resolve_ref_image(p, tid, i)
        if rf is None:
            break
        ref_files.append(rf)

    is_img2img = bool(ref_files)
    log("[job] mode=%s refs=%d denoise=%.2f %dx%d steps=%d",
        "img2img" if is_img2img else "txt2img",
        len(ref_files), denoise, w, h, steps)

    wf = {
        "4": {"class_type": "CheckpointLoaderSimple",
              "inputs": {"ckpt_name": ckpt}},
        "6": {"class_type": "CLIPTextEncode",
              "inputs": {"text": prompt_text, "clip": ["4", 1]}},
        "7": {"class_type": "CLIPTextEncode",
              "inputs": {"text": negative, "clip": ["4", 1]}},
    }

    node_id = 8
    if is_img2img:
        # img2img path: LoadImage for each ref, then KSampler with denoise < 1
        for i, rf in enumerate(ref_files):
            lid = str(10 + i * 2)       # 10, 12, 14...
            ks_id = str(11 + i * 2)     # 11, 13, 15...
            vd_id = str(12 + i * 2)     # 12, 14, 16...
            si_id = str(13 + i * 2)     # 13, 15, 17...
            wf[lid] = {"class_type": "LoadImage",
                        "inputs": {"image": rf}}
            wf[ks_id] = {"class_type": "KSampler",
                          "inputs": {
                              "model": ["4", 0], "seed": seed, "steps": steps,
                              "cfg": cfg, "sampler_name": sampler,
                              "scheduler": scheduler,
                              "positive": ["6", 0], "negative": ["7", 0],
                              "latent_image": [lid, 0],
                              "denoise": denoise}}
            wf[vd_id] = {"class_type": "VAEDecode",
                          "inputs": {"samples": [ks_id, 0], "vae": ["4", 2]}}
            wf[si_id] = {"class_type": "SaveImage",
                          "inputs": {"images": [vd_id, 0],
                                     "filename_prefix": f"{PREFIX}_ref{i}_{tid[:8]}"}}
        # No EmptyLatentImage needed for img2img
        output_node_ids = [str(13 + i * 2) for i in range(len(ref_files))]
    else:
        # txt2img path: empty latent + single KSampler
        wf["5"] = {"class_type": "EmptyLatentImage",
                   "inputs": {"width": w, "height": h, "batch_size": batch}}
        wf["3"] = {"class_type": "KSampler",
                   "inputs": {
                       "model": ["4", 0], "seed": seed, "steps": steps,
                       "cfg": cfg, "sampler_name": sampler, "scheduler": scheduler,
                       "positive": ["6", 0], "negative": ["7", 0],
                       "latent_image": ["5", 0], "denoise": 1.0}}
        wf["8"] = {"class_type": "VAEDecode",
                   "inputs": {"samples": ["3", 0], "vae": ["4", 2]}}
        wf["9"] = {"class_type": "SaveImage",
                   "inputs": {"images": ["8", 0], "filename_prefix": PREFIX}}
        output_node_ids = ["9"]

    info = {"width": w, "height": h, "steps": steps, "cfg": cfg,
            "sampler_name": sampler, "scheduler": scheduler,
            "seed": seed, "batch_size": batch, "checkpoint": ckpt,
            "mode": "img2img" if is_img2img else "txt2img",
            "ref_count": len(ref_files), "denoise": denoise}
    return wf, info, output_node_ids


def queue_get():
    return comfy_get_json("/queue", timeout=HIST_TIMEOUT)


def own_task_queued():
    """Prevent pile-up: is one of OUR workflows still running / pending?"""
    try:
        q = queue_get()
    except Exception:
        return False
    for item in (q.get("queue_running", []) + q.get("queue_pending", [])):
        wf = item[2] if len(item) > 2 and isinstance(item[2], dict) else {}
        # Match any SaveImage node with our prefix
        for nid, node in wf.items():
            if (isinstance(node, dict) and node.get("class_type") == "SaveImage"
                    and node.get("inputs", {}).get("filename_prefix", "").startswith(PREFIX)):
                return True
    return False


def cancel_own_prompt(pid):
    """On timeout/failure, remove OUR job from ComfyUI."""
    if not pid:
        return
    try:
        q = queue_get()
        running = [str(x[1]) for x in q.get("queue_running", []) if len(x) > 1]
        if str(pid) in running:
            try:
                comfy_post_json("/interrupt", {}, timeout=HIST_TIMEOUT)
            except Exception:
                pass
    except Exception:
        pass
    try:
        comfy_post_json("/queue", {"delete": [pid]}, timeout=HIST_TIMEOUT)
        log("[cleanup] removed own prompt %s from ComfyUI queue", str(pid)[:8])
    except Exception as e:
        log("[cleanup][warn] could not delete prompt %s: %s", str(pid)[:8], e)


def run_workflow(p, tid=None):
    """Submit -> poll /history -> fetch PNGs -> list of base64 strings."""
    ckpt = get_checkpoint()
    samplers = get_samplers()
    wf, info, output_node_ids = build_workflow(p, ckpt, samplers, tid)

    pid = None
    try:
        res = comfy_post_json("/prompt", {"prompt": wf}, timeout=30)
        node_errors = res.get("node_errors") or {}
        if node_errors:
            raise RuntimeError("ComfyUI rejected workflow: " +
                               json.dumps(node_errors, ensure_ascii=False)[:600])
        pid = res.get("prompt_id")
        if not pid:
            raise RuntimeError("POST /prompt returned no prompt_id: " + str(res)[:300])
        log("[job] prompt_id=%s", pid)

        started = time.time()
        last_beat = 0
        outputs = None
        while time.time() - started < MAX_WAIT_SEC:
            elapsed = int(time.time() - started)
            try:
                hist = comfy_get_json("/history/" + urllib.parse.quote(pid),
                                      timeout=HIST_TIMEOUT)
            except Exception:
                hist = {}
            entry = hist.get(pid) if isinstance(hist, dict) else None
            if entry:
                status = entry.get("status") or {}
                outputs = entry.get("outputs") or None
                if outputs:
                    break
                if status.get("status_str") == "error":
                    raise RuntimeError("ComfyUI execution failed: " +
                                       json.dumps(status, ensure_ascii=False)[:500])
            if elapsed - last_beat >= 30:
                log("[job] waiting ... %ds (ComfyUI may be busy sampling)", elapsed)
                last_beat = elapsed
            time.sleep(POLL_INTERVAL)

        if not outputs:
            raise RuntimeError(
                "timeout waiting for ComfyUI outputs (%ds). SDXL on 6GB is very "
                "slow; lower width/height/steps or install an SD1.5 checkpoint."
                % MAX_WAIT_SEC)

        images = []
        for nid in output_node_ids:
            saved = outputs.get(nid, {}).get("images") or []
            for item in saved:
                q = urllib.parse.urlencode({
                    "filename": item.get("filename", ""),
                    "subfolder": item.get("subfolder", ""),
                    "type": item.get("type", "output"),
                })
                png = comfy_get_bytes("/view?" + q, timeout=60)
                images.append(base64.b64encode(png).decode("ascii"))
        log("[job] done in %ds, %d image(s)", int(time.time() - started), len(images))
        return images, info
    except Exception:
        cancel_own_prompt(pid)
        raise


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        try:
            log("[http] " + fmt % args)
        except Exception:
            pass

    def _send(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path
        if path == "/healthz":
            try:
                st = comfy_get_json("/system_stats", timeout=5)
                ck = get_checkpoint()
                ok = True
                detail = "ok"
            except Exception as e:
                st, ck, ok, detail = {}, None, False, str(e)[:200]
            self._send(200, {
                "ok": ok, "comfyui_8188": detail, "port": PORT,
                "checkpoint": ck,
                "busy": RUN_LOCK.locked(),
                "comfyui_version": (st.get("system", {}) or {}).get("comfyui_version", ""),
            })
            return
        self._send(404, {"error": "not found"})

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path
        if path not in ("/sdapi/v1/txt2img", "/sdapi/v1/text2img"):
            self._send(404, {"error": "not found"})
            return
        try:
            length = int(self.headers.get("Content-Length") or 0)
            p = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
        except Exception as e:
            self._send(400, {"error": "bad json: %s" % e})
            return
        if own_task_queued():
            self._send(503, {"error": "a previous image job is still queued in ComfyUI"})
            return
        if not RUN_LOCK.acquire(blocking=False):
            self._send(503, {"error": "another image job is running (6GB VRAM, serialized)"})
            return
        try:
            images, info = run_workflow(p, tid=tid)
            self._send(200, {"images": images, "parameters": info})
        except Exception as e:
            log("[error] %s\n%s", e, traceback.format_exc())
            self._send(500, {"error": str(e)[:800]})
        finally:
            RUN_LOCK.release()


import uuid  # needed for tid generation above


def main():
    try:
        comfy_get_json("/system_stats", timeout=5)
        log("[boot] ComfyUI 8188 reachable, checkpoint=%s", get_checkpoint())
    except Exception as e:
        log("[boot][WARN] ComfyUI 8188 not reachable yet: %s (will retry per request)", e)
    srv = ThreadingHTTPServer((HOST, PORT), Handler)
    srv.daemon_threads = True
    log("[boot] image adapter listening on http://%s:%d", HOST, PORT)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()


if __name__ == "__main__":
    main()
