# -*- coding: utf-8 -*-
"""
core/protocols.py -- 多协议适配层 (Adapter 模式)

让 Enhanced Gateways 同时接受四种客户端协议, 内部统一转成 OpenAI 格式走现有路由,
响应再转回客户端期望的格式:

  * OpenAI   /v1/chat/completions            (原生, 不改)
  * OpenAI Responses /v1/responses           (Codex CLI / 新版 SDK)
  * Anthropic /v1/messages                   (Claude Code / Claude Code CLI)
  * Gemini   /v1beta/models/*:generateContent (Gemini CLI / 原生 SDK)
  * Ollama   /api/chat  /api/generate  /api/tags

设计: `to_openai()` 返回 (统一 payload, protocol 标记);
      `from_openai()` 依据标记把统一响应转回对应协议。
纯标准库, 不依赖任何 SDK。
"""
import json
import time
import uuid

# ---------------------------------------------------------------- 工具

def extract_text(openai_resp):
    """
    从响应里安全取出文本。

    兼容三种结构:
      1. 统一 OpenAI 响应 (choices[0].message.content) —— 主路径
      2. 已被 from_openai() 转出的 Anthropic 响应 (content[].text)
      3. 已被 from_openai() 转出的 Responses 响应 (output[].content[].text)
    流式包装 (anthropic_sse/responses_sse) 拿到的是 after 链转换后的 body,
    若不兼容后者会取到空文本 —— 这是此前 Claude Code stream 返回空的根因。

    兼容推理模型: 有些上游 (DeepSeek / gemma / agnes 等) 在 max_tokens 较小时
    会把额度全花在 reasoning_content 上, 导致 content 为空或缺失。
    此时按顺序回退到其它字段, 避免协议转换返回空答案。
    """
    if not isinstance(openai_resp, dict):
        return ""
    # 已被转成 Anthropic Messages 结构 (content: [{type:text, text:...}])
    if openai_resp.get("type") == "message" and isinstance(openai_resp.get("content"), list):
        parts = [str(b.get("text", "")) for b in openai_resp["content"]
                 if isinstance(b, dict) and b.get("type") == "text" and b.get("text")]
        if parts:
            return "\n".join(parts)
    # 已被转成 Responses 结构 (output: [{content: [{type:output_text, text:...}]}])
    if openai_resp.get("object") == "response" and isinstance(openai_resp.get("output"), list):
        parts = []
        for item in openai_resp["output"]:
            if not isinstance(item, dict):
                continue
            for b in (item.get("content") or []):
                if isinstance(b, dict) and b.get("type") in ("output_text", "text") and b.get("text"):
                    parts.append(str(b["text"]))
        if parts:
            return "\n".join(parts)
    try:
        ch = openai_resp["choices"][0]
        msg = ch.get("message") or ch.get("delta") or {}
        c = msg.get("content")
        if isinstance(c, str) and c.strip():
            return c
        if isinstance(c, list):  # 多模态 content
            joined = "".join(
                b.get("text", "") for b in c
                if isinstance(b, dict) and b.get("type") == "text")
            if joined.strip():
                return joined
        if isinstance(c, dict) and "text" in c:
            return str(c["text"])
        # 推理模型兜底: content 为空时退到 reasoning_content / text
        for key in ("text", "reasoning_content", "reasoning"):
            v = msg.get(key) or ch.get(key)
            if isinstance(v, str) and v.strip():
                return v
        return ""
    except Exception:
        return ""


def _usage(openai_resp):
    u = (openai_resp or {}).get("usage") or {} if isinstance(openai_resp, dict) else {}
    # Anthropic/Responses 转换后 usage 用 input_tokens/output_tokens,
    # OpenAI 原生用 prompt_tokens/completion_tokens —— 两种都取, 避免流式 usage=0。
    pin = u.get("prompt_tokens") or u.get("input_tokens") or 0
    pout = u.get("completion_tokens") or u.get("output_tokens") or 0
    return (
        int(pin or 0),
        int(pout or 0),
    )


def _blocks_to_content(content):
    """Anthropic content 块 -> OpenAI content。"""
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    parts, texts = [], []
    for b in content:
        if not isinstance(b, dict):
            continue
        t = b.get("type")
        if t == "text":
            texts.append(str(b.get("text", "")))
        elif t == "image":
            src = b.get("source") or {}
            if src.get("type") == "base64":
                mt = src.get("media_type", "image/png")
                data = src.get("data", "")
                parts.append({"type": "image_url",
                              "image_url": {"url": "data:%s;base64,%s" % (mt, data)}})
        elif t == "tool_result":
            texts.append(str(b.get("content", "")))
    if parts:
        for s in texts:
            parts.append({"type": "text", "text": s})
        return parts
    return "\n".join(texts)


# ---------------------------------------------------------------- 协议识别

def detect_protocol(path):
    p = (path or "").split("?", 1)[0]
    if p.rstrip("/").endswith("/messages"):
        return "anthropic"
    if p.rstrip("/").endswith("/responses"):
        return "responses"
    if ":generateContent" in p or ":streamGenerateContent" in p:
        return "gemini"
    if "/api/chat" in p or "/api/generate" in p or "/api/tags" in p or "/api/embeddings" in p:
        return "ollama"
    return "openai"


def model_from_path(path, default=""):
    """Gemini 路径 /v1beta/models/gemini-2.0-flash:generateContent 中取模型名。"""
    p = (path or "").split("?", 1)[0]
    marker = "/models/"
    if marker in p:
        rest = p.split(marker, 1)[1]
        for sep in (":", "/"):
            if sep in rest:
                rest = rest.split(sep, 1)[0]
                break
        return rest
    return default


# ---------------------------------------------------------------- 入站 -> OpenAI

def to_openai(payload, protocol, path=""):
    """把任意协议请求体转成统一 OpenAI chat payload。"""
    if not isinstance(payload, dict):
        payload = {}
    if protocol == "anthropic":
        return _anthropic_to_openai(payload)
    if protocol == "responses":
        return _responses_to_openai(payload)
    if protocol == "gemini":
        return _gemini_to_openai(payload, path)
    if protocol == "ollama":
        return _ollama_to_openai(payload, path)
    return dict(payload)


def _anthropic_to_openai(p):
    out = {
        "model": p.get("model") or "auto",
        "messages": [],
        "stream": bool(p.get("stream")),
    }
    sys = p.get("system")
    if sys:
        if isinstance(sys, list):
            sys = "\n".join(str(b.get("text", "")) if isinstance(b, dict) else str(b)
                            for b in sys)
        out["messages"].append({"role": "system", "content": str(sys)})
    for m in p.get("messages") or []:
        if not isinstance(m, dict):
            continue
        role = m.get("role", "user")
        if role not in ("user", "assistant", "system"):
            role = "user"
        out["messages"].append({"role": role,
                                "content": _blocks_to_content(m.get("content"))})
    if p.get("max_tokens") is not None:
        out["max_tokens"] = p["max_tokens"]
    if p.get("temperature") is not None:
        out["temperature"] = p["temperature"]
    if p.get("top_p") is not None:
        out["top_p"] = p["top_p"]
    if p.get("stop_sequences"):
        out["stop"] = p["stop_sequences"]
    # 标记为「非原生」, 供响应转换与流式判断
    out["_eg_protocol"] = "anthropic"
    return out


def _responses_to_openai(p):
    """
    OpenAI Responses -> Chat Completions。

    Responses 的 input 可为字符串或 content part 列表; instructions 单独成段。
    这里只做「能走现有 chat 路由」的最小转换, 不做工具/推理块的完整语义映射。
    """
    out = {
        "model": p.get("model") or "auto",
        "messages": [],
        "stream": bool(p.get("stream")),
    }
    ins = p.get("instructions")
    if ins:
        out["messages"].append({"role": "system", "content": str(ins)})

    def parts_to_text(parts):
        texts = []
        for b in parts or []:
            if not isinstance(b, dict):
                texts.append(str(b))
                continue
            t = b.get("type")
            if t in ("input_text", "output_text", "text"):
                texts.append(str(b.get("text", "")))
            elif t == "image_url":
                texts.append("[image]")
            elif t == "input_image":
                texts.append("[image]")
        return "\n".join(texts)

    inp = p.get("input")
    if isinstance(inp, str):
        out["messages"].append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                out["messages"].append({"role": "user", "content": str(item)})
                continue
            role = item.get("role", "user")
            if role not in ("user", "assistant", "system", "developer"):
                role = "user"
            if role == "developer":
                role = "system"
            content = item.get("content")
            if isinstance(content, list):
                content = parts_to_text(content)
            out["messages"].append({"role": role, "content": content or ""})

    if p.get("max_output_tokens") is not None:
        out["max_tokens"] = p["max_output_tokens"]
    if p.get("temperature") is not None:
        out["temperature"] = p["temperature"]
    if p.get("top_p") is not None:
        out["top_p"] = p["top_p"]
    out["_eg_protocol"] = "responses"
    return out


def _gemini_to_openai(p, path=""):
    out = {"model": p.get("model") or model_from_path(path) or "auto",
           "messages": [], "stream": False}
    si = p.get("systemInstruction") or p.get("system_instruction")
    if isinstance(si, dict):
        parts = si.get("parts") or []
        txt = "".join(str(x.get("text", "")) for x in parts if isinstance(x, dict))
    else:
        txt = str(si or "")
    if txt:
        out["messages"].append({"role": "system", "content": txt})
    for c in p.get("contents") or []:
        if not isinstance(c, dict):
            continue
        role = c.get("role", "user")
        role = "assistant" if role == "model" else "user"
        parts = c.get("parts") or []
        text = "".join(str(x.get("text", "")) for x in parts if isinstance(x, dict))
        out["messages"].append({"role": role, "content": text})
    gc = p.get("generationConfig") or {}
    if gc.get("maxOutputTokens"):
        out["max_tokens"] = gc["maxOutputTokens"]
    if gc.get("temperature") is not None:
        out["temperature"] = gc["temperature"]
    if gc.get("topP") is not None:
        out["top_p"] = gc["topP"]
    if gc.get("stopSequences"):
        out["stop"] = gc["stopSequences"]
    out["_eg_protocol"] = "gemini"
    return out


def _ollama_to_openai(p, path=""):
    out = {"model": p.get("model") or "auto", "messages": [],
           "stream": bool(p.get("stream"))}
    if p.get("system"):
        out["messages"].append({"role": "system", "content": str(p["system"])})
    msgs = p.get("messages")
    if isinstance(msgs, list) and msgs:
        for m in msgs:
            if isinstance(m, dict):
                out["messages"].append({"role": m.get("role", "user"),
                                        "content": m.get("content", "")})
    elif p.get("prompt"):
        out["messages"].append({"role": "user", "content": str(p["prompt"])})
    opts = p.get("options") or {}
    if opts.get("temperature") is not None:
        out["temperature"] = opts["temperature"]
    if opts.get("num_predict"):
        out["max_tokens"] = opts["num_predict"]
    out["_eg_protocol"] = "ollama"
    return out


# ---------------------------------------------------------------- 出站 <- OpenAI

def from_openai(openai_resp, protocol, model="auto", status=200):
    """把统一 OpenAI 响应转成客户端协议格式。"""
    if status != 200 or not isinstance(openai_resp, dict):
        err = (openai_resp or {}).get("error") if isinstance(openai_resp, dict) else None
        msg = err.get("message") if isinstance(err, dict) else (str(err) if err else "upstream error")
        if protocol == "anthropic":
            return {"type": "error", "error": {"type": "api_error", "message": msg}}
        if protocol == "gemini":
            return {"error": {"code": status, "message": msg, "status": "INTERNAL"}}
        if protocol == "responses":
            return {"type": "error", "error": {"message": msg, "type": "api_error"}}
        if protocol == "ollama":
            return {"error": msg}
        return openai_resp
    text = extract_text(openai_resp)
    pin, pout = _usage(openai_resp)
    if protocol == "anthropic":
        return {
            "id": "msg_" + uuid.uuid4().hex[:24],
            "type": "message", "role": "assistant", "model": model,
            "content": [{"type": "text", "text": text}],
            "stop_reason": "end_turn", "stop_sequence": None,
            "usage": {"input_tokens": pin, "output_tokens": pout},
        }
    if protocol == "responses":
        return {
            "id": "resp_" + uuid.uuid4().hex[:24],
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "model": model,
            "output": [{
                "type": "message", "id": "msg_" + uuid.uuid4().hex[:20],
                "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }],
            "usage": {"input_tokens": pin, "output_tokens": pout,
                      "total_tokens": pin + pout},
        }
    if protocol == "gemini":
        return {
            "candidates": [{
                "content": {"parts": [{"text": text}], "role": "model"},
                "finishReason": "STOP", "index": 0, "safetyRatings": [],
            }],
            "usageMetadata": {
                "promptTokenCount": pin, "candidatesTokenCount": pout,
                "totalTokenCount": pin + pout,
            },
            "modelVersion": model,
        }
    if protocol == "ollama":
        return {
            "model": model,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "message": {"role": "assistant", "content": text},
            "done": True, "done_reason": "stop",
            "prompt_eval_count": pin, "eval_count": pout,
        }
    return openai_resp


def openai_to_ollama_tags(models_resp):
    """/v1/models -> /api/tags。"""
    out = {"models": []}
    for m in (models_resp or {}).get("data", []) or []:
        mid = m.get("id", "") if isinstance(m, dict) else str(m)
        out["models"].append({
            "name": mid, "model": mid,
            "modified_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "size": 0, "digest": "", "details": {"family": "enhanced"},
        })
    return out


def anthropic_sse(openai_resp, model="auto"):
    """把非流式响应包装成 Anthropic Messages SSE 事件序列 (供 stream=true 客户端)。"""
    text = extract_text(openai_resp)
    pin, pout = _usage(openai_resp)
    mid = "msg_" + uuid.uuid4().hex[:24]

    def ev(name, obj):
        return "event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))

    chunks = [
        ev("message_start", {"type": "message_start", "message": {
            "id": mid, "type": "message", "role": "assistant", "model": model,
            "content": [], "stop_reason": None, "stop_sequence": None,
            "usage": {"input_tokens": pin, "output_tokens": 0}}}),
        ev("content_block_start", {"type": "content_block_start", "index": 0,
                                   "content_block": {"type": "text", "text": ""}}),
        ev("content_block_delta", {"type": "content_block_delta", "index": 0,
                                   "delta": {"type": "text_delta", "text": text}}),
        ev("content_block_stop", {"type": "content_block_stop", "index": 0}),
        ev("message_delta", {"type": "message_delta",
                             "delta": {"stop_reason": "end_turn", "stop_sequence": None},
                             "usage": {"output_tokens": pout}}),
        ev("message_stop", {"type": "message_stop"}),
    ]
    return "".join(chunks).encode("utf-8")


def responses_sse(openai_resp, model="auto"):
    """把非流式响应包装成 Responses API 的 SSE 事件序列 (供 stream=true 客户端)。"""
    text = extract_text(openai_resp)
    pin, pout = _usage(openai_resp)
    rid = "resp_" + uuid.uuid4().hex[:24]
    mid = "msg_" + uuid.uuid4().hex[:20]

    def ev(name, obj):
        return "event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))

    base = {"id": rid, "object": "response", "model": model,
            "created_at": int(time.time())}
    chunks = [
        ev("response.created", {"type": "response.created",
                                "response": dict(base, status="in_progress")}),
        ev("response.in_progress", {"type": "response.in_progress",
                                    "response": dict(base, status="in_progress")}),
        ev("response.output_item.added", {
            "type": "response.output_item.added", "output_index": 0,
            "item": {"type": "message", "id": mid, "status": "in_progress",
                     "role": "assistant", "content": []}}),
        ev("response.content_part.added", {
            "type": "response.content_part.added", "item_id": mid,
            "output_index": 0, "content_index": 0,
            "part": {"type": "output_text", "text": "", "annotations": []}}),
        ev("response.output_text.delta", {
            "type": "response.output_text.delta", "item_id": mid,
            "output_index": 0, "content_index": 0, "delta": text}),
        ev("response.output_text.done", {
            "type": "response.output_text.done", "item_id": mid,
            "output_index": 0, "content_index": 0, "text": text}),
        ev("response.output_item.done", {
            "type": "response.output_item.done", "output_index": 0,
            "item": {"type": "message", "id": mid, "status": "completed",
                     "role": "assistant",
                     "content": [{"type": "output_text", "text": text,
                                  "annotations": []}]}}),
        ev("response.completed", {"type": "response.completed",
                                  "response": dict(base, status="completed",
                                                   output=[{"type": "message", "id": mid,
                                                            "status": "completed",
                                                            "role": "assistant",
                                                            "content": [{"type": "output_text",
                                                                         "text": text,
                                                                         "annotations": []}]}],
                                                   usage={"input_tokens": pin,
                                                          "output_tokens": pout,
                                                          "total_tokens": pin + pout})}),
    ]
    return "".join(chunks).encode("utf-8")
