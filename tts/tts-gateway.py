# -*- coding: utf-8 -*-
"""
tts-gateway.py -- Enhanced TTS 网关 (OpenAI 兼容 /v1/audio/speech)

设计:
  * 暴露 OpenAI 兼容端点 POST /v1/audio/speech (input/voice/model/response_format -> 音频字节)
    以及 GET /v1/audio/speech (返回非 404, 供 finalize.py 的合成前探测使用)。
  * 引擎链 (config.sources 顺序): 远端 OpenAI 兼容 TTS 作为主链路 (如 BosonAI Higgs),
    本地 edge-tts 作为兜底 (免费、免密钥)。任一段失败自动落到下一段。
  * 凭证解析复用 shared/crypto_dpapi.resolve_credential_value: 每个 source 的
    api_key 支持 ref:<槽位> (集中凭证库) / ENC[...] / env:XXX, 并向后兼容
    旧 api_key_env (纯变量名, 从 os.environ / env.local.bat 读)。
  * 复用 shared/gw_core 安全层 (check_inbound_auth / validate_bind_host / LAN 中继) 与
    core.router 注册式路由, 与 llm/image/video 三网关保持一致。

依赖: shared/gw_core.py, core/(config / router / EG)
"""
import os
import sys
import json
import time
import asyncio
import io
import tempfile
import shutil

# ---- 路径: 把项目根 (含 core/) 与 shared/ 放进 sys.path ----
_HERE = os.path.dirname(os.path.abspath(__file__))
_EG_ROOT = os.path.abspath(os.path.join(_HERE, ".."))
for _p in (_EG_ROOT, os.path.join(_EG_ROOT, "shared")):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import gw_core
import crypto_dpapi
import core as EG
from core.router import Router
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

BASE_DIR = _HERE
CONFIG_PATH = os.path.join(BASE_DIR, "tts-config.json")
PID_PATH = os.path.join(BASE_DIR, "tts-gateway.pid")

CFG = {}
LOG = None
ENGINES = []  # 由 config.sources 构建: [{"name","type","base_url?","api_key_env?","default_model?"}]

CT_MAP = {
    "mp3": "audio/mpeg", "wav": "audio/wav", "opus": "audio/opus",
    "aac": "audio/aac", "flac": "audio/flac", "ogg": "audio/ogg",
    "pcm": "audio/pcm", "m4a": "audio/mp4",
}


def _utc_day():
    return time.strftime("%Y-%m-%d", time.gmtime())


def _resolve_key(raw):
    """解析引擎凭证, 支持三种写法 (与集中凭证库其它网关一致):

    - ``ref:<槽位>``  → shared/credentials.json 集中凭证库 (DPAPI 解密)
    - ``ENC[...]``    → 配置内 DPAPI 密文
    - ``env:XXX``     → 环境变量 (兼容旧写法)
    - 纯变量名 ``XXX`` → 兼容旧 api_key_env: 先 os.environ, 再 shared/env.local.bat

    返回明文 key (无则空串)。注意: 纯变量名**不能**直接交给
    crypto_dpapi.resolve_credential_value —— 它把非 env:/ENC 的字符串原样返回,
    「变量名本身」会被当成有效 key, 导致未配置密钥的远端引擎误入引擎链、带着
    假 token 发请求 (401 Invalid API key)。故在此显式区分 ref:/ENC/env: 前缀。
    """
    raw = (raw or "").strip()
    if not raw:
        return ""
    if raw.startswith("ref:") or raw.startswith("ENC[") or raw.startswith("env:"):
        try:
            return crypto_dpapi.resolve_credential_value(raw) or ""
        except Exception:
            return ""
    # 纯变量名: 兼容旧 api_key_env 语义
    v = os.environ.get(raw, "")
    if v:
        return v
    try:
        v = gw_core.env_local_value(raw)
        if v:
            return v
    except Exception:
        pass
    return ""


def _cred_source(spec):
    """给 /status 展示凭证来源类型 (不泄露明文):
    credstore(ref:) / encrypted(ENC) / env(env: 或纯变量名) / none。"""
    s = (spec or "").strip()
    if s.startswith("ref:"):
        return "credstore"
    if s.startswith("ENC["):
        return "encrypted"
    if s:
        return "env"
    return "none"


def _source_states():
    """列出 config.sources 全部配置源及其状态, 供 /status 与控制面板展示。

    state: active(已生效) / no_key(缺密钥, 待配置) / disabled(enabled=false) / skipped
    """
    active_names = [e["name"] for e in ENGINES]
    out = []
    for i, s in enumerate(CFG.get("sources") or [], 1):
        name = s.get("name") or s.get("type") or ("source-%d" % i)
        key_spec = s.get("api_key") or s.get("api_key_env") or ""
        key_env = s.get("api_key_env") or ""
        cred_src = _cred_source(key_spec)
        if s.get("enabled") is False:
            state, reason = "disabled", "enabled=false（默认关闭）"
        elif name in active_names:
            state, reason = "active", "已生效"
        elif key_spec and not _resolve_key(key_spec):
            state, reason = "no_key", "凭证 %s 未配置（自动跳过）" % key_spec
        else:
            state, reason = "skipped", "未加入引擎链"
        out.append({
            "order": i,
            "name": name,
            "type": s.get("type"),
            "state": state,
            "reason": reason,
            "chain_index": (active_names.index(name) + 1) if name in active_names else None,
            "base_url": s.get("base_url") or "",
            "default_model": s.get("default_model") or "",
            "model_override": s.get("model_override") or "",
            "api_key_env": key_env,
            "credential": key_spec,   # 凭证引用串 (ref:/ENC/env:/变量名), 不含明文
            "credential_source": cred_src,
            "enabled": s.get("enabled") is not False,
        })
    return out


# -------------------------------------------------------------- 引擎实现
def _edge_stream(text, voice):
    import edge_tts
    comm = edge_tts.Communicate(text, voice)
    bio = io.BytesIO()
    async def _run():
        async for chunk in comm.stream():
            if chunk.get("type") == "audio":
                bio.write(chunk["data"])
    asyncio.run(asyncio.wait_for(_run(), timeout=60))
    return bio.getvalue()


def _engine_edge(text, voice, fmt, model, log):
    try:
        import edge_tts  # noqa: F401
    except Exception as e:
        return None, "edge_tts 不可用: %s" % e
    voice = voice or CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    if (voice or "").lower() in ("default", "none", ""):
        voice = CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    try:
        audio = _edge_stream(text, voice)
    except Exception as e:
        return None, "edge_tts 异常: %s" % e
    if not audio:
        return None, "edge_tts 返回空音频"
    if fmt != "mp3":
        audio = _maybe_convert(audio, fmt, log)
    return audio, None


def _engine_openai(text, voice, fmt, model, src, log):
    base = (src.get("base_url") or "").rstrip("/")
    if not base:
        return None, "openai 引擎 %s 缺少 base_url" % src.get("name")
    url = base + "/audio/speech"
    key = _resolve_key(src.get("api_key") or src.get("api_key_env"))
    # model_override: 把通用占位模型名 (如 tts-1) 映射到该引擎真实模型 (如 higgs-tts-v3)
    model = src.get("model_override") or model or src.get("default_model") or "tts-1"
    voice = voice or CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    fmt = fmt if fmt in CT_MAP else "mp3"
    payload = {"input": text, "model": model, "response_format": fmt}
    # omit_voice: 部分引擎 (如 BosonAI) 无内置音色名, 不传 voice 时走默认音色
    if not src.get("omit_voice"):
        payload["voice"] = voice
    try:
        import urllib.request
        import urllib.error
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + (key or ""),
                     "User-Agent": "enhanced-tts-gateway"},
        )
        # 强制绕过系统代理

        proxy_handler = urllib.request.ProxyHandler({})

        opener = urllib.request.build_opener(proxy_handler)

        with opener.open(req, timeout=60) as resp:
            audio = resp.read()
        if not audio:
            return None, "openai 引擎 %s 返回空音频" % src.get("name")
        # 远端若忽略 response_format 返回了其他容器, 这里按声明的 fmt 透传即可
        if fmt != "mp3":
            audio = _maybe_convert(audio, fmt, log, source_fmt_hint=fmt)
        return audio, None
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return None, "openai 引擎 %s HTTP %s %s" % (src.get("name"), e.code, body)
    except Exception as e:
        return None, "openai 引擎 %s: %s" % (src.get("name"), e)


_FFMPEG_FALLBACKS = (
    r"E:\<USER>\AI\OpenMontage\tools\ffmpeg\ffmpeg.exe",
    r"E:\<USER>\AI\OpenMontage\tools\ffmpeg\ffmpeg",
)

_FMT_EXT = {"mp3": "mp3", "aac": "m4a", "m4a": "m4a", "flac": "flac", "ogg": "ogg", "opus": "opus"}


def _ffmpeg_exe():
    """定位 ffmpeg: 配置 ffmpeg_path > PATH > 本机已知路径。找不到返回 None。"""
    p = (CFG or {}).get("ffmpeg_path")
    if p and os.path.exists(p):
        return p
    w = shutil.which("ffmpeg")
    if w:
        return w
    for c in _FFMPEG_FALLBACKS:
        if os.path.exists(c):
            return c
    return None


def _convert_from_wav(wav_bytes, fmt, log):
    """把 wav 字节转成目标格式 (需要 ffmpeg)。不可用则原样返回 wav。"""
    if fmt == "wav":
        return wav_bytes
    ff = _ffmpeg_exe()
    if not ff:
        if log:
            log.warning("ffmpeg 不可用, 无法把 wav 转 %s, 直接返回 wav 字节", fmt)
        return wav_bytes
    ext = _FMT_EXT.get(fmt, fmt)
    tmp = tempfile.mkdtemp(prefix="egtts_")
    src_path = os.path.join(tmp, "in.wav")
    out_path = os.path.join(tmp, "out." + ext)
    try:
        with open(src_path, "wb") as f:
            f.write(wav_bytes)
        import subprocess
        cmd = [ff, "-y", "-i", src_path]
        if ext == "mp3":
            cmd += ["-b:a", "128k"]
        cmd.append(out_path)
        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=120, check=False)
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            with open(out_path, "rb") as f:
                return f.read()
        if log:
            log.warning("ffmpeg 转 %s 失败, 回退原始 wav 字节", fmt)
        return wav_bytes
    except Exception as e:
        if log:
            log.warning("ffmpeg 转 %s 异常: %s (回退 wav)", fmt, e)
        return wav_bytes
    finally:
        try:
            shutil.rmtree(tmp, ignore_errors=True)
        except Exception:
            pass


def _engine_llama_tts(text, voice, fmt, model, src, log):
    """llama.cpp llama-server 的 OpenAI 兼容 /v1/audio/speech (LFM3-Omni / LFM3-Audio 等)。

    与标准 OpenAI TTS 的差异是服务端限制, 不是本网关选择:
      * response_format 只接受 wav / pcm, 传 mp3 会被 400 拒绝
        -> 这里固定向服务端要 wav, 再按调用方要求的格式本地转码
      * voice 只接受模型预定义音色 (LFM3 系列为 female / male),
        edge-tts 风格音色名 (zh-CN-XiaoxiaoNeural) 会被拒 -> 做一次映射
      * 语言用 /tts 的 lang 参数 (src.tts_lang, 如 zh)
    """
    base = (src.get("base_url") or "").rstrip("/")
    if not base:
        return None, "llama-tts 引擎 %s 缺少 base_url" % src.get("name")
    url = base + "/audio/speech"
    model = src.get("model_override") or model or src.get("default_model") or "tts"

    allowed = src.get("voices") or ["female", "male"]
    allowed_l = [str(x).lower() for x in allowed]
    v = (voice or "").strip().lower()
    if v in allowed_l:
        vv = voice
    elif "male" in v and "female" not in v and "male" in allowed_l:
        vv = "male"
    else:
        vv = src.get("default_voice") or (allowed[0] if allowed else "female")

    payload = {"input": text, "model": model, "response_format": "wav", "voice": vv}
    lang = src.get("tts_lang")
    if lang:
        payload["lang"] = lang
    try:
        import urllib.request
        import urllib.error
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(
            url, data=data,
            headers={"Content-Type": "application/json",
                     "User-Agent": "enhanced-tts-gateway"},
        )
        # 强制绕过系统代理 (本地服务走代理会 502)
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        timeout = int(src.get("timeout_sec") or 180)
        with opener.open(req, timeout=timeout) as resp:
            audio = resp.read()
        if not audio:
            return None, "llama-tts 引擎 %s 返回空音频" % src.get("name")
        if fmt not in ("wav", "pcm"):
            audio = _convert_from_wav(audio, fmt, log)
        return audio, None
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return None, "llama-tts 引擎 %s HTTP %s %s" % (src.get("name"), e.code, body)
    except Exception as e:
        return None, "llama-tts 引擎 %s: %s" % (src.get("name"), e)


def _engine_unrealspeech(text, voice, fmt, model, src, log):
    """Unreal Speech: POST {base}/speech (Sync=true) -> JSON {AudioResults:[{Audio:<base64>}]}。

    注意: Unreal Speech 主要提供英文音色 (VoiceId 形如 English_USA_Female_1),
    无中文音色; 传入 edge-tts 风格音色 (含 Neural/-) 时会回退默认英文音色。
    """
    import base64 as _b64
    import urllib.request as _ur
    import urllib.error as _ue
    base = (src.get("base_url") or "https://api.v7.unrealspeech.com").rstrip("/")
    url = base + "/speech"
    key = _resolve_key(src.get("api_key") or src.get("api_key_env"))
    # 传入中文 edge-tts 音色 (含 Neural/-) 时对 Unreal 无效, 回退英文默认音色
    if (voice or "").endswith("Neural") or "-" in (voice or ""):
        voice = "English_USA_Female_1"
    voice = voice or "English_USA_Female_1"
    audio_format = fmt if fmt in ("mp3", "wav", "ogg", "flac", "aac", "opus") else "mp3"
    payload = {"Text": text, "VoiceId": voice, "AudioFormat": audio_format,
               "Bitrate": "192k", "Speed": "0", "Sync": True}
    try:
        data = json.dumps(payload).encode("utf-8")
        req = _ur.Request(
            url, data=data,
            headers={"Content-Type": "application/json",
                     "Authorization": "Bearer " + (key or ""),
                     "User-Agent": "enhanced-tts-gateway"},
        )
        # 强制绕过系统代理

        proxy_handler = urllib.request.ProxyHandler({})

        opener = urllib.request.build_opener(proxy_handler)

        with opener.open(req, timeout=60) as resp:
            body = resp.read()
        try:
            js = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return None, "unrealspeech 返回非 JSON: %r" % body[:120]
        results = (js.get("AudioResults") or [])
        if not results:
            # 有时错误以 {Error/Message} 形式返回
            return None, "unrealspeech 无音频结果: %s" % str(js)[:200]
        b64 = results[0].get("Audio") or ""
        if not b64:
            return None, "unrealspeech 音频字段为空: %s" % str(js)[:200]
        audio = _b64.b64decode(b64)
        if not audio:
            return None, "unrealspeech 解码后为空"
        if audio_format != "mp3":
            audio = _maybe_convert(audio, audio_format, log, source_fmt_hint=audio_format)
        return audio, None
    except _ue.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", "replace")[:200]
        except Exception:
            pass
        return None, "unrealspeech HTTP %s %s" % (e.code, body)
    except Exception as e:
        return None, "unrealspeech: %s" % e


def _maybe_convert(audio_bytes, fmt, log, source_fmt_hint=None):
    """把 mp3 字节转成目标格式 (需要 ffmpeg)。不可用则回退 mp3。"""
    if fmt == "mp3":
        return audio_bytes
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        if log:
            log.warning("ffmpeg 不可用, 无法转 %s, 回退 mp3", fmt)
        return audio_bytes
    out_ext = "wav" if fmt == "pcm" else fmt  # pcm 无容器, 用 wav 承载
    try:
        with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as fin:
            fin.write(audio_bytes)
            in_path = fin.name
        out_path = in_path + "." + out_ext
        import subprocess
        subprocess.run([ffmpeg, "-y", "-i", in_path, out_path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=60, check=False)
        if os.path.exists(out_path) and os.path.getsize(out_path) > 0:
            with open(out_path, "rb") as f:
                data = f.read()
            try:
                os.remove(in_path); os.remove(out_path)
            except Exception:
                pass
            return data
    except Exception as e:
        if log:
            log.warning("ffmpeg 转 %s 失败: %s, 回退 mp3", fmt, e)
    return audio_bytes


def synthesize(text, voice, fmt, model, log):
    """按引擎链依次尝试, 返回 (bytes, engine_name, err_str)。"""
    errs = []
    for eng in ENGINES:
        t = eng.get("type")
        if t == "edge-tts":
            audio, e = _engine_edge(text, voice, fmt, model, log)
        elif t == "openai":
            audio, e = _engine_openai(text, voice, fmt, model, eng, log)
        elif t == "unrealspeech":
            audio, e = _engine_unrealspeech(text, voice, fmt, model, eng, log)
        elif t == "llama-tts":
            audio, e = _engine_llama_tts(text, voice, fmt, model, eng, log)
        else:
            continue
        if audio:
            if log:
                log.info("TTS 合成成功: engine=%s bytes=%d fmt=%s", eng["name"], len(audio), fmt)
            return audio, eng["name"], None
        errs.append("%s:%s" % (eng["name"], e))
        if log:
            log.warning("TTS 引擎 %s 失败, 尝试下一个: %s", eng["name"], e)
    return None, None, " | ".join(errs) if errs else "no engine configured"


def build_engines(cfg):
    srcs = cfg.get("sources") or []
    out = []
    for s in srcs:
        if s.get("enabled") is False:
            if LOG:
                LOG.info("引擎 %s 已显式禁用 (enabled=false), 跳过", s.get("name") or s.get("type"))
            continue
        t = s.get("type")
        name = s.get("name") or t
        if t in ("openai", "unrealspeech"):
            cred = s.get("api_key") or s.get("api_key_env") or ""
            if cred and not _resolve_key(cred):
                # 远端引擎凭证未配置：跳过（不报每次合成的失败），留 edge-tts 兜底
                if LOG:
                    LOG.warning("跳过 %s 引擎 %s：凭证 %s 无法解析（在面板「凭证管理」绑定槽位，或在 shared/env.local.bat 填入后重启即可启用）", t, name, cred)
                continue
            out.append({
                "name": name, "type": t,
                "base_url": s.get("base_url"),
                "api_key": s.get("api_key") or "",
                "api_key_env": s.get("api_key_env") or "",
                "default_model": s.get("default_model"),
                "model_override": s.get("model_override"),
                "omit_voice": bool(s.get("omit_voice")),
            })
        elif t == "edge-tts":
            out.append({"name": name, "type": t})
        elif t == "llama-tts":
            # 本地 llama-server 承载的 TTS (LFM3-Omni / LFM3-Audio): 无凭证, 需 base_url
            out.append({
                "name": name, "type": t,
                "base_url": s.get("base_url"),
                "default_model": s.get("default_model"),
                "model_override": s.get("model_override"),
                "default_voice": s.get("default_voice"),
                "voices": s.get("voices") or ["female", "male"],
                "tts_lang": s.get("tts_lang"),
                "timeout_sec": s.get("timeout_sec") or 180,
            })
        else:
            if LOG:
                LOG.warning("忽略未知 TTS 引擎类型: %s", t)
    return out


# -------------------------------------------------------------- HTTP 处理
class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "Enhanced-TTS-Gateway/1.0"

    def _send(self, status, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        try:
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def _send_bytes(self, status, data, content_type):
        try:
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Accept-Ranges", "none")
            self.end_headers()
            self.wfile.write(data)
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass

    def _read_body(self):
        try:
            length = int(self.headers.get("Content-Length", 0) or 0)
        except ValueError:
            length = 0
        if length <= 0:
            return ""
        try:
            return self.rfile.read(length).decode("utf-8", "replace")
        except Exception:
            return ""

    def do_GET(self):
        if not gw_core.check_inbound_auth(self, CFG.get("security")):
            return
        fn = ROUTER.dispatch("GET", self.path)
        if fn is None:
            self._send(404, {"error": "not found"})
            return
        try:
            fn(self, {"path": self.path})
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass
        except Exception as e:
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e)}})

    def do_POST(self):
        if not gw_core.check_inbound_auth(self, CFG.get("security")):
            return
        raw = self._read_body()
        fn = ROUTER.dispatch("POST", self.path)
        if fn is None:
            self._send(404, {"error": "not found"})
            return
        try:
            fn(self, {"path": self.path, "raw": raw})
        except (ConnectionAbortedError, BrokenPipeError, OSError):
            pass
        except Exception as e:
            self._send(500, {"error": {"message": "%s: %s" % (type(e).__name__, e)}})


# -------------------------------------------------------------- 路由
ROUTER = Router("tts")


@ROUTER.post("/v1/audio/speech")
def _tts_speech(h, ctx):
    try:
        req = json.loads(ctx.get("raw") or "{}")
    except Exception:
        h._send(400, {"error": {"message": "invalid JSON body"}})
        return
    text = (req.get("input") or "").strip()
    if not text:
        h._send(400, {"error": {"message": "field 'input' is required"}})
        return
    voice = req.get("voice") or CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    fmt = (req.get("response_format") or CFG.get("default_format") or "mp3").lower()
    model = req.get("model") or None
    audio, used, err = synthesize(text, voice, fmt, model, LOG)
    if audio is None:
        h._send(502, {"error": {"message": "TTS 合成失败: 所有引擎均不可用 (%s)" % err}})
        return
    h._send_bytes(200, audio, CT_MAP.get(fmt, "audio/mpeg"))


@ROUTER.get("/v1/audio/speech")
def _tts_speech_probe(h, ctx):
    # 探测端点: 返回非 404 (让 finalize.py 的合成前探测判定为可用)
    h._send(200, {
        "ok": True, "service": "enhanced-tts-gateway",
        "engines": [e["name"] for e in ENGINES],
        "default_voice": CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural",
    })


@ROUTER.get("/healthz", "/health", exact=True)
def _tts_health(h, ctx):
    h._send(200, EG.health_payload("tts", ROUTER, {
        "service": "enhanced-tts-gateway",
        "day": _utc_day(),
        "engines": [e["name"] for e in ENGINES],
        "default_voice": CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural",
    }))


@ROUTER.get("/status", exact=True)
def _tts_status(h, ctx):
    # engines = 实际生效的引擎链; sources = config 里全部配置源 (含停用/待密钥)
    h._send(200, {
        "service": "enhanced-tts-gateway",
        "port": int(CFG.get("port", 8796)),
        "engines": ENGINES,
        "engine_chain": [e["name"] for e in ENGINES],
        "sources": _source_states(),
        "default_voice": CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural",
        "default_format": CFG.get("default_format") or "mp3",
        "time": _utc_day(),
    })


@ROUTER.get("/activity", exact=True)
def _tts_activity(h, ctx):
    h._send(200, {"service": "enhanced-tts-gateway", "activity": []})


@ROUTER.get("/v1/models", exact=True)
def _tts_models(h, ctx):
    """列出 TTS 模型: 通用入口 tts-1 + 每个配置源的真实模型 ID。

    旧实现把所有引擎都笼统标成 tts-1, 外部「模型列表」因此看不到 TTS 模型。
    state/chain_index 让调用方能区分「已生效 / 待密钥 / 已停用」。
    """
    default_voice = CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural"
    data = [{
        "id": "tts-1", "object": "model", "owned_by": "enhanced-tts-gateway",
        "type": "tts", "name": "通用入口（按引擎链自动选择）",
        "voices": default_voice,
    }]
    seen = {"tts-1"}
    for s in _source_states():
        mid = s.get("model_override") or s.get("default_model") or s["name"]
        if s["type"] == "edge-tts":
            mid = default_voice
        if mid in seen:
            mid = "%s/%s" % (s["name"], mid)
        seen.add(mid)
        data.append({
            "id": mid, "object": "model", "owned_by": s["name"],
            "type": "tts", "engine_type": s["type"],
            "state": s["state"], "chain_index": s["chain_index"],
            "voices": ("edge-tts 全部音色" if s["type"] == "edge-tts"
                       else ("female / male" if s["type"] == "llama-tts"
                             else "远端引擎自有音色")),
        })
    h._send(200, {"object": "list", "data": data})


@ROUTER.get("/admin/routes", exact=True)
def _tts_routes(h, ctx):
    h._send(200, {"service": "enhanced-tts-gateway", "routes": ROUTER.table()})


@ROUTER.get("/admin/enhanced", exact=True)
def _tts_enhanced(h, ctx):
    h._send(200, {"service": "enhanced-tts-gateway", "version": EG.__version__,
                  "engines": [e["name"] for e in ENGINES]})


@ROUTER.get("/", exact=True)
def _tts_index(h, ctx):
    h._send(200, {
        "service": "enhanced-tts-gateway",
        "endpoints": ["POST /v1/audio/speech", "GET /v1/audio/speech (probe)",
                      "GET /healthz", "GET /status", "GET /v1/models"],
        "engines": [e["name"] for e in ENGINES],
    })


# 注: 未匹配路径由 do_GET/do_POST 在 ROUTER.dispatch 返回 None 时统一返回 404,
#     无需注册 catch-all (Router 为「后注册优先」, catch-all 会覆盖具体路由)。


# -------------------------------------------------------------- 主流程
def main():
    global CFG, LOG, ENGINES

    if not os.path.exists(CONFIG_PATH):
        print("[错误] 配置文件不存在: %s" % CONFIG_PATH)
        sys.exit(1)

    CFG = gw_core.load_config(CONFIG_PATH)
    # Enhanced: 端口可配置化 (env > enhanced-config.json > 默认), 写回 CFG 保证一致
    EG.bootstrap_port("tts", CFG)
    gw_core.set_base_dir(_HERE)
    # 日志路径相对网关目录解析（不依赖启动 CWD），保证与控制面板读取位置 (tts/logs/tts-gateway.log) 一致
    _lp = CFG.get("log_path") or ""
    if _lp and not os.path.isabs(_lp):
        _lp = os.path.normpath(os.path.join(BASE_DIR, _lp))
    LOG = gw_core.init_log("tts-gateway", _lp or None)

    host = CFG.get("host", "127.0.0.1")
    port = int(CFG.get("port", 8796))

    ENGINES = build_engines(CFG)
    if not ENGINES:
        LOG.warning("未配置任何 TTS 引擎 (config.sources 为空)")

    # 入站安全: 绑定地址校验 + 迁移告警
    _sec = CFG.get("security") or {}
    _ok, _reason = gw_core.validate_bind_host(host)
    if not _ok:
        LOG.error("安全: 拒绝绑定 %s:%d —— %s", host, port, _reason)
        print("[安全] 拒绝绑定 %s:%d —— %s" % (host, port, _reason))
        sys.exit(1)
    if not gw_core.is_loopback_host(host) and not (_sec.get("inbound_auth") or {}).get("enabled"):
        LOG.warning("安全告警: 网关绑定到非环回地址 %s 但未启用 inbound_auth, 同网设备可无密钥调用!", host)
        print("[安全告警] 网关绑定 %s 但未启用入站鉴权; 建议配置 security.inbound_auth 或改回 127.0.0.1" % host)

    if not gw_core.enforce_single_instance(host, port, LOG):
        sys.exit(1)
    gw_core.write_pid(PID_PATH)

    LOG.info("=" * 64)
    LOG.info("TTS 网关  (tts-gateway)")
    LOG.info("  端口 : %s:%d", host, port)
    LOG.info("  角色 : 文本转语音 (OpenAI 兼容 /v1/audio/speech)")
    LOG.info("  PID  : %d", os.getpid())
    LOG.info("  时间 : %s", time.strftime("%Y-%m-%d %H:%M:%S"))
    LOG.info("  引擎链: %s", " -> ".join(e["name"] for e in ENGINES) or "(空)")
    LOG.info("  默认音色: %s", CFG.get("default_voice") or "zh-CN-XiaoxiaoNeural")
    LOG.info("=" * 64)
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleTitleW("TTS 网关 · 端口 %d · TTS" % port)
    except Exception:
        pass

    # LAN 中继 (可选): 核心只绑环回, 跨机访问由中继承接
    _lan = (_sec.get("lan") or {})
    if _lan.get("enabled"):
        try:
            from lan_relay import start_relay
            start_relay(_lan, core_port=port, log=LOG)
        except Exception as _e:
            LOG.error("LAN 中继启动失败: %s", _e)

    srv = ThreadingHTTPServer((host, port), Handler)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        LOG.info("收到中断信号, 网关关闭")
    finally:
        try:
            srv.server_close()
        except Exception:
            pass
        try:
            if os.path.exists(PID_PATH):
                os.remove(PID_PATH)
        except Exception:
            pass


if __name__ == "__main__":
    main()
