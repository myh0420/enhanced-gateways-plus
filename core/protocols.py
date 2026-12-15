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
        content = m.get("content")
        # assistant: text / tool_use -> content + tool_calls
        if role == "assistant":
            blocks = content if isinstance(content, list) else \
                [{"type": "text", "text": "" if content is None else str(content)}]
            texts, calls = [], []
            for b in blocks:
                if not isinstance(b, dict):
                    texts.append(str(b))
                    continue
                t = b.get("type")
                if t == "text":
                    texts.append(str(b.get("text", "")))
                elif t == "tool_use":
                    calls.append({
                        "id": b.get("id") or ("call_" + uuid.uuid4().hex[:16]),
                        "type": "function",
                        "function": {
                            "name": b.get("name") or "",
                            "arguments": json.dumps(b.get("input") or {},
                                                    ensure_ascii=False),
                        },
                    })
                # thinking / redacted_thinking: 上游不接受, 丢弃
            text = "\n".join(x for x in texts if x)
            msg = {"role": "assistant", "content": text if text else None}
            if calls:
                msg["tool_calls"] = calls
            if text or calls:
                out["messages"].append(msg)
            continue
        # user: tool_result 必须变成独立的 role=tool 消息, 且排在用户正文之前
        if role == "user" and isinstance(content, list):
            tool_msgs, keep = [], []
            for b in content:
                if isinstance(b, dict) and b.get("type") == "tool_result":
                    tool_msgs.append({
                        "role": "tool",
                        "tool_call_id": b.get("tool_use_id") or "",
                        "content": _tool_result_text(b),
                    })
                else:
                    keep.append(b)
            if tool_msgs:
                out["messages"].extend(tool_msgs)
                if keep:
                    out["messages"].append({"role": "user",
                                            "content": _blocks_to_content(keep)})
                continue
        if role not in ("user", "assistant", "system"):
            role = "user"
        out["messages"].append({"role": role,
                                "content": _blocks_to_content(content)})
    if p.get("max_tokens") is not None:
        out["max_tokens"] = p["max_tokens"]
    if p.get("temperature") is not None:
        out["temperature"] = p["temperature"]
    if p.get("top_p") is not None:
        out["top_p"] = p["top_p"]
    if p.get("stop_sequences"):
        out["stop"] = p["stop_sequences"]
    # 工具声明: Anthropic {name, description, input_schema} -> OpenAI function
    tools = _anthropic_tools_to_openai(p.get("tools"))
    if tools:
        out["tools"] = tools
        tc = _anthropic_tool_choice_to_openai(p.get("tool_choice"))
        if tc is not None:
            out["tool_choice"] = tc
    # 标记为「非原生」, 供响应转换与流式判断
    out["_eg_protocol"] = "anthropic"
    return out


def _tool_result_text(block):
    """tool_result.content 可为字符串或内容块数组。"""
    c = block.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        parts = []
        for b in c:
            if isinstance(b, dict):
                if b.get("type") == "text":
                    parts.append(str(b.get("text", "")))
                elif b.get("type") == "image":
                    parts.append("[image]")
            elif b is not None:
                parts.append(str(b))
        return "\n".join(parts)
    if c is None:
        return ""
    return str(c)


def _anthropic_tools_to_openai(tools):
    out = []
    for t in tools or []:
        if not isinstance(t, dict):
            continue
        name = t.get("name")
        if not name:
            continue
        fn = {"name": str(name)}
        if t.get("description"):
            fn["description"] = str(t["description"])
        schema = t.get("input_schema")
        fn["parameters"] = schema if isinstance(schema, dict) else {
            "type": "object", "properties": {}}
        out.append({"type": "function", "function": fn})
    return out


def _anthropic_tool_choice_to_openai(tc):
    """auto/any/none/tool -> OpenAI tool_choice。"""
    if not isinstance(tc, dict):
        if isinstance(tc, str):
            return {"auto": "auto", "any": "required", "none": "none"}.get(tc)
        return None
    t = tc.get("type")
    if t == "auto":
        return "auto"
    if t == "any":
        return "required"
    if t == "none":
        return "none"
    if t == "tool" and tc.get("name"):
        return {"type": "function", "function": {"name": tc["name"]}}
    return None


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

    def _img_url(b):
        """input_image / image_url part -> URL 字符串。

        Responses 的 input_image 是 {"type":"input_image","image_url":"https://..."},
        也接受 {"image_url":{"url":...}} 与 data: base64。取不到就当没有图。
        """
        u = b.get("image_url")
        if isinstance(u, dict):
            u = u.get("url")
        if not u:
            u = b.get("url")
        return str(u) if u else ""

    def parts_to_content(parts, allow_images=True):
        """Responses content part 列表 -> chat content。

        纯文本时返回字符串（与改动前逐字一致，零副作用）；出现图片且允许时
        返回 content 数组，把 input_image/image_url 转成 chat 的 image_url part。
        此前一律降级成字面量 "[image]"，上游根本没看到图，视觉任务静默退化成
        纯文本 —— 调用方拿到的是"模型说没看到图片"，很难归因到协议转换。
        """
        texts, images = [], []
        for b in parts or []:
            if not isinstance(b, dict):
                texts.append(str(b))
                continue
            t = b.get("type")
            if t in ("input_text", "output_text", "text"):
                texts.append(str(b.get("text", "")))
            elif t in ("input_image", "image_url"):
                u = _img_url(b) if allow_images else ""
                if u:
                    one = {"type": "image_url", "image_url": {"url": u}}
                    det = b.get("detail")
                    if det:
                        one["image_url"]["detail"] = det
                    images.append(one)
                else:
                    texts.append("[image]")
            elif t in ("input_file", "file"):
                texts.append("[file]")
        if not images:
            return "\n".join(texts)
        head = [{"type": "text", "text": "\n".join(texts)}] if texts else []
        return head + images

    inp = p.get("input")
    if isinstance(inp, str):
        out["messages"].append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        for item in inp:
            if not isinstance(item, dict):
                out["messages"].append({"role": "user", "content": str(item)})
                continue
            ityp = item.get("type")
            # 工具往返: Responses 把 assistant 的调用和 tool 的结果都放在 input 里,
            # 各是一种 item 类型, 必须换成 chat 的 tool_calls / role=tool。
            if ityp == "function_call":
                out["messages"].append({
                    "role": "assistant", "content": None,
                    "tool_calls": [{
                        "id": item.get("call_id") or item.get("id") or
                              ("call_" + uuid.uuid4().hex[:16]),
                        "type": "function",
                        "function": {"name": item.get("name") or "",
                                     "arguments": item.get("arguments") or "{}"},
                    }],
                })
                continue
            if ityp == "function_call_output":
                out["messages"].append({
                    "role": "tool",
                    "tool_call_id": item.get("call_id") or "",
                    "content": item.get("output") if isinstance(item.get("output"), str)
                               else json.dumps(item.get("output"), ensure_ascii=False),
                })
                continue
            role = item.get("role", "user")
            if role not in ("user", "assistant", "system", "developer"):
                role = "user"
            if role == "developer":
                role = "system"
            content = item.get("content")
            if isinstance(content, list):
                # 图片只在 user/assistant 里才是合法内容；system/developer 里
                # 仍按文本展开，避免把图片塞进上游不接受的 message 结构。
                content = parts_to_content(content, allow_images=(role == "user"))
            out["messages"].append({"role": role, "content": content or ""})

    if p.get("max_output_tokens") is not None:
        out["max_tokens"] = p["max_output_tokens"]
    if p.get("temperature") is not None:
        out["temperature"] = p["temperature"]
    if p.get("top_p") is not None:
        out["top_p"] = p["top_p"]
    # 工具: Responses 是扁平结构 {type:"function", name, parameters},
    # chat 是嵌套 {type:"function", function:{name, parameters}}。
    conv, _names = [], []
    for t in (p.get("tools") or []):
        if not isinstance(t, dict) or t.get("type") != "function":
            continue
        fn = t.get("function") if isinstance(t.get("function"), dict) else t
        name = fn.get("name")
        if not name:
            continue
        conv.append({"type": "function", "function": {
            "name": name,
            "description": fn.get("description") or "",
            "parameters": fn.get("parameters") or {"type": "object", "properties": {}},
        }})
    if conv:
        out["tools"] = conv
        tc = p.get("tool_choice")
        if isinstance(tc, str) and tc in ("auto", "required", "none"):
            out["tool_choice"] = tc
        elif isinstance(tc, dict) and tc.get("name"):
            out["tool_choice"] = {"type": "function",
                                  "function": {"name": tc.get("name")}}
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
        texts, calls, tool_msgs = [], [], []
        for part in parts:
            if not isinstance(part, dict):
                texts.append(str(part))
                continue
            # Gemini 的函数调用/结果都是 parts 里的独立字段, 没有 OpenAI 的
            # tool_calls / role=tool 结构, 这里一一对应过去。
            if part.get("functionCall"):
                fc = part["functionCall"] or {}
                calls.append({
                    "id": "call_" + uuid.uuid4().hex[:16],
                    "type": "function",
                    "function": {"name": fc.get("name") or "",
                                 "arguments": json.dumps(fc.get("args") or {},
                                                         ensure_ascii=False)},
                })
            elif part.get("functionResponse"):
                fr = part["functionResponse"] or {}
                resp = fr.get("response")
                tool_msgs.append({
                    "role": "tool",
                    "tool_call_id": "call_" + str(fr.get("name") or "fn"),
                    "content": resp if isinstance(resp, str)
                               else json.dumps(resp, ensure_ascii=False),
                })
            else:
                texts.append(str(part.get("text", "")))
        text = "\n".join(t for t in texts if t)
        if role == "assistant":
            msg = {"role": "assistant", "content": text or None}
            if calls:
                msg["tool_calls"] = calls
            if text or calls:
                out["messages"].append(msg)
        else:
            out["messages"].extend(tool_msgs)
            out["messages"].append({"role": "user", "content": text})
    gc = p.get("generationConfig") or {}
    if gc.get("maxOutputTokens"):
        out["max_tokens"] = gc["maxOutputTokens"]
    if gc.get("temperature") is not None:
        out["temperature"] = gc["temperature"]
    if gc.get("topP") is not None:
        out["top_p"] = gc["topP"]
    if gc.get("stopSequences"):
        out["stop"] = gc["stopSequences"]
    # 工具: Gemini 的 functionDeclarations -> OpenAI tools
    conv = []
    for t in (p.get("tools") or []):
        if not isinstance(t, dict):
            continue
        for fd in (t.get("functionDeclarations") or []):
            if not isinstance(fd, dict) or not fd.get("name"):
                continue
            conv.append({"type": "function", "function": {
                "name": fd.get("name"),
                "description": fd.get("description") or "",
                "parameters": fd.get("parameters") or {"type": "object", "properties": {}},
            }})
    if conv:
        out["tools"] = conv
        mode = (((p.get("toolConfig") or {}).get("functionCallingConfig") or {})
                .get("mode"))
        mapped = {"ANY": "required", "AUTO": "auto", "NONE": "none"}.get(
            str(mode or "").upper())
        if mapped:
            out["tool_choice"] = mapped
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
                msg = {"role": m.get("role", "user"),
                       "content": m.get("content", "")}
                # Ollama 的工具调用格式与 OpenAI 一致, 原样带过去即可
                if m.get("tool_calls"):
                    msg["tool_calls"] = m["tool_calls"]
                if m.get("tool_call_id"):
                    msg["tool_call_id"] = m["tool_call_id"]
                out["messages"].append(msg)
    elif p.get("prompt"):
        out["messages"].append({"role": "user", "content": str(p["prompt"])})
    if isinstance(p.get("tools"), list):
        conv = [t for t in p["tools"]
                if isinstance(t, dict) and t.get("type") == "function"]
        if conv:
            out["tools"] = conv
    opts = p.get("options") or {}
    if opts.get("temperature") is not None:
        out["temperature"] = opts["temperature"]
    if opts.get("num_predict"):
        out["max_tokens"] = opts["num_predict"]
    out["_eg_protocol"] = "ollama"
    return out


# ---------------------------------------------------------------- 出站 <- OpenAI

def _stop_reason(openai_resp):
    """OpenAI finish_reason -> Anthropic stop_reason。"""
    try:
        fr = ((openai_resp.get("choices") or [{}])[0] or {}).get("finish_reason")
    except Exception:
        fr = None
    return {
        "length": "max_tokens",
        "tool_calls": "tool_use",
        "function_call": "tool_use",
        "content_filter": "end_turn",
        "stop": "end_turn",
    }.get(str(fr or "").lower(), "end_turn")


def anthropic_blocks(openai_resp):
    """OpenAI message -> Anthropic content blocks (text + tool_use)。"""
    if not isinstance(openai_resp, dict):
        return []
    try:
        ch = (openai_resp.get("choices") or [{}])[0] or {}
        msg = ch.get("message") or ch.get("delta") or {}
    except Exception:
        return []
    blocks = []
    c = msg.get("content")
    if isinstance(c, list):
        text = "".join(str(b.get("text", "")) for b in c if isinstance(b, dict))
    elif isinstance(c, str):
        text = c
    else:
        text = ""
    if not text.strip():
        # 推理模型: content 空但 reasoning_content 有内容时仍给一个 text 块
        for k in ("reasoning_content", "reasoning"):
            v = msg.get(k)
            if isinstance(v, str) and v.strip():
                text = v
                break
    if text:
        blocks.append({"type": "text", "text": text})
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        raw = fn.get("arguments")
        if isinstance(raw, str):
            try:
                args = json.loads(raw) if raw.strip() else {}
            except Exception:
                args = {"_raw": raw}
        elif isinstance(raw, dict):
            args = raw
        else:
            args = {}
        blocks.append({
            "type": "tool_use",
            "id": tc.get("id") or ("toolu_" + uuid.uuid4().hex[:20]),
            "name": fn.get("name") or "",
            "input": args if isinstance(args, dict) else {},
        })
    return blocks


def _openai_tool_calls(openai_resp):
    """取 OpenAI 响应里的工具调用, 统一成 [{id, name, args, raw}]。

    arguments 在上游是 JSON 字符串, 各家客户端要的形态不同 (Gemini 要对象、
    Responses 要原样字符串), 所以两种都留着。
    """
    try:
        msg = ((openai_resp.get("choices") or [{}])[0] or {}).get("message") or {}
    except Exception:
        return []
    calls = []
    for c in (msg.get("tool_calls") or []):
        if not isinstance(c, dict):
            continue
        fn = c.get("function") or {}
        raw = fn.get("arguments")
        try:
            args = json.loads(raw) if isinstance(raw, str) and raw else (raw or {})
        except Exception:
            args = {}
        if not isinstance(args, dict):
            args = {"value": args}
        calls.append({
            "id": c.get("id") or ("call_" + uuid.uuid4().hex[:16]),
            "name": fn.get("name") or "",
            "args": args,
            "raw": raw if isinstance(raw, str) else json.dumps(args, ensure_ascii=False),
        })
    return calls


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
        blocks = anthropic_blocks(openai_resp)
        has_tool = any(b.get("type") == "tool_use" for b in blocks)
        if not blocks:
            blocks = [{"type": "text", "text": ""}]
        return {
            "id": "msg_" + uuid.uuid4().hex[:24],
            "type": "message", "role": "assistant", "model": model,
            "content": blocks,
            "stop_reason": "tool_use" if has_tool else _stop_reason(openai_resp),
            "stop_sequence": None,
            "usage": {"input_tokens": pin, "output_tokens": pout},
        }
    if protocol == "responses":
        calls = _openai_tool_calls(openai_resp)
        if calls:
            output = [{"type": "function_call", "id": c["id"], "call_id": c["id"],
                       "name": c["name"], "arguments": c["raw"],
                       "status": "completed"} for c in calls]
        else:
            output = [{
                "type": "message", "id": "msg_" + uuid.uuid4().hex[:20],
                "status": "completed", "role": "assistant",
                "content": [{"type": "output_text", "text": text, "annotations": []}],
            }]
        return {
            "id": "resp_" + uuid.uuid4().hex[:24],
            "object": "response",
            "created_at": int(time.time()),
            "status": "completed",
            "model": model,
            "output": output,
            "usage": {"input_tokens": pin, "output_tokens": pout,
                      "total_tokens": pin + pout},
        }
    if protocol == "gemini":
        calls = _openai_tool_calls(openai_resp)
        parts = [{"text": text}] if text else []
        for c in calls:
            parts.append({"functionCall": {"name": c["name"], "args": c["args"]}})
        if not parts:
            parts = [{"text": ""}]
        return {
            "candidates": [{
                "content": {"parts": parts, "role": "model"},
                "finishReason": "STOP", "index": 0, "safetyRatings": [],
            }],
            "usageMetadata": {
                "promptTokenCount": pin, "candidatesTokenCount": pout,
                "totalTokenCount": pin + pout,
            },
            "modelVersion": model,
        }
    if protocol == "ollama":
        calls = _openai_tool_calls(openai_resp)
        msg = {"role": "assistant", "content": text}
        if calls:
            msg["tool_calls"] = [{"function": {"name": c["name"],
                                               "arguments": c["args"]}}
                                 for c in calls]
        return {
            "model": model,
            "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "message": msg,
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
    """把非流式响应包装成 Anthropic Messages SSE 事件序列 (stream=true 的兜底路径)。

    带 tool_calls 时按 tool_use 块输出 (start + input_json_delta + stop),
    否则只有一个 text 块。真正的逐字转发见 AnthropicStreamTranslator。
    """
    pin, pout = _usage(openai_resp)
    mid = "msg_" + uuid.uuid4().hex[:24]
    blocks = anthropic_blocks(openai_resp)
    if not blocks:
        blocks = [{"type": "text", "text": ""}]
    has_tool = any(b.get("type") == "tool_use" for b in blocks)

    def ev(name, obj):
        return "event: %s\ndata: %s\n\n" % (name, json.dumps(obj, ensure_ascii=False))

    chunks = [ev("message_start", {"type": "message_start", "message": {
        "id": mid, "type": "message", "role": "assistant", "model": model,
        "content": [], "stop_reason": None, "stop_sequence": None,
        "usage": {"input_tokens": pin, "output_tokens": 0}}})]
    for i, b in enumerate(blocks):
        if b.get("type") == "tool_use":
            chunks.append(ev("content_block_start", {
                "type": "content_block_start", "index": i,
                "content_block": {"type": "tool_use", "id": b["id"],
                                  "name": b["name"], "input": {}}}))
            chunks.append(ev("content_block_delta", {
                "type": "content_block_delta", "index": i,
                "delta": {"type": "input_json_delta",
                          "partial_json": json.dumps(b.get("input") or {},
                                                     ensure_ascii=False)}}))
        else:
            chunks.append(ev("content_block_start", {
                "type": "content_block_start", "index": i,
                "content_block": {"type": "text", "text": ""}}))
            chunks.append(ev("content_block_delta", {
                "type": "content_block_delta", "index": i,
                "delta": {"type": "text_delta", "text": b.get("text") or ""}}))
        chunks.append(ev("content_block_stop", {"type": "content_block_stop", "index": i}))
    chunks.append(ev("message_delta", {
        "type": "message_delta",
        "delta": {"stop_reason": "tool_use" if has_tool else _stop_reason(openai_resp),
                  "stop_sequence": None},
        "usage": {"output_tokens": pout}}))
    chunks.append(ev("message_stop", {"type": "message_stop"}))
    return "".join(chunks).encode("utf-8")


class AnthropicStreamTranslator:
    """OpenAI chat SSE 分片 -> Anthropic Messages SSE 事件 (逐块实时转换)。

    用法:
        tr = AnthropicStreamTranslator(model)
        tr.start()               # 连接建立后立刻发 message_start
        tr.feed(openai_chunk)    # 每收到一个 data: {json} 调一次, 返回要写的字节
        tr.finish()              # 收到 [DONE] 或流结束

    只做流式所需的最小状态机: 文本块按需打开/关闭, 工具调用按 index 缓存到
    拿到 id+name 后再开块 (OpenAI 首片只给 id/name, 参数随后分片到达)。
    thinking / reasoning 内容当前不转 (Anthropic thinking 块需要签名, 语义不同)。
    """

    def __init__(self, model="auto"):
        self.model = model
        self.msg_id = "msg_" + uuid.uuid4().hex[:24]
        self._next_index = 0
        self._open = None            # (index, kind) 当前打开的块
        self._tools = {}             # openai tool index -> {"idx","id","name","args"}
        self._started = False
        self._finished = False
        self.stop_reason = None
        self.input_tokens = 0
        self.output_tokens = 0

    # -- 内部 -------------------------------------------------------
    @staticmethod
    def _ev(name, obj):
        return ("event: %s\ndata: %s\n\n"
                % (name, json.dumps(obj, ensure_ascii=False))).encode("utf-8")

    def _close_open(self):
        if not self._open:
            return b""
        idx, _kind = self._open
        self._open = None
        return self._ev("content_block_stop", {"type": "content_block_stop",
                                               "index": idx})

    def _open_text(self):
        if self._open and self._open[1] == "text":
            return b""
        out = self._close_open()
        idx = self._next_index
        self._next_index += 1
        self._open = (idx, "text")
        return out + self._ev("content_block_start", {
            "type": "content_block_start", "index": idx,
            "content_block": {"type": "text", "text": ""}})

    # -- 对外 -------------------------------------------------------
    def start(self):
        if self._started:
            return b""
        self._started = True
        return self._ev("message_start", {"type": "message_start", "message": {
            "id": self.msg_id, "type": "message", "role": "assistant",
            "model": self.model, "content": [], "stop_reason": None,
            "stop_sequence": None,
            "usage": {"input_tokens": self.input_tokens, "output_tokens": 0}}})

    def feed(self, chunk):
        if not isinstance(chunk, dict):
            return b""
        if chunk.get("error"):
            err = chunk["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            return self._ev("error", {"type": "error", "error": {
                "type": "api_error", "message": str(msg or "upstream error")}})
        usage = chunk.get("usage") or {}
        if usage:
            self.input_tokens = usage.get("prompt_tokens") or self.input_tokens
            self.output_tokens = usage.get("completion_tokens") or self.output_tokens
        try:
            choice = (chunk.get("choices") or [{}])[0] or {}
        except Exception:
            return b""
        delta = choice.get("delta") or {}
        out = b""
        piece = delta.get("content")
        if isinstance(piece, str) and piece:
            out += self._open_text()
            idx = self._open[0] if self._open else 0
            out += self._ev("content_block_delta", {
                "type": "content_block_delta", "index": idx,
                "delta": {"type": "text_delta", "text": piece}})
        for tc in delta.get("tool_calls") or []:
            if not isinstance(tc, dict):
                continue
            ti = tc.get("index", 0)
            fn = tc.get("function") or {}
            st = self._tools.setdefault(
                ti, {"idx": None, "id": None, "name": None, "args": ""})
            if tc.get("id"):
                st["id"] = tc["id"]
            if fn.get("name"):
                st["name"] = fn["name"]
            frag = fn.get("arguments")
            if isinstance(frag, str) and frag:
                st["args"] += frag
            # id+name 齐了才开块; 之前到达的参数字节先缓存
            if st["idx"] is None and st["id"] and st["name"]:
                out += self._close_open()
                st["idx"] = self._next_index
                self._next_index += 1
                out += self._ev("content_block_start", {
                    "type": "content_block_start", "index": st["idx"],
                    "content_block": {"type": "tool_use", "id": st["id"],
                                      "name": st["name"], "input": {}}})
                self._open = (st["idx"], "tool_use")
                if st["args"]:
                    out += self._ev("content_block_delta", {
                        "type": "content_block_delta", "index": st["idx"],
                        "delta": {"type": "input_json_delta",
                                  "partial_json": st["args"]}})
                    st["args"] = ""
            elif st["idx"] is not None and isinstance(frag, str) and frag:
                out += self._ev("content_block_delta", {
                    "type": "content_block_delta", "index": st["idx"],
                    "delta": {"type": "input_json_delta", "partial_json": frag}})
        fr = choice.get("finish_reason")
        if fr:
            self.stop_reason = {
                "length": "max_tokens", "tool_calls": "tool_use",
                "function_call": "tool_use", "stop": "end_turn",
                "content_filter": "end_turn",
            }.get(str(fr).lower(), "end_turn")
        return out

    def finish(self):
        if self._finished:
            return b""
        self._finished = True
        out = self._close_open()
        out += self._ev("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": self.stop_reason or
                      ("tool_use" if self._tools else "end_turn"),
                      "stop_sequence": None},
            "usage": {"output_tokens": self.output_tokens}})
        out += self._ev("message_stop", {"type": "message_stop"})
        return out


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
