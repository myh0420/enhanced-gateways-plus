#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
自测: responses / gemini / ollama 三协议的工具映射 (批 6)  -- 2026-12-07
====================================================================
这三条链路此前只转纯文本: 工具声明被丢掉, 工具往返也不认。结果是从这三条路
进来的编码 agent 永远拿不到 tool_call, 只能看着模型"嘴上说要调工具"。

A 组 Responses 请求侧: 扁平 tools -> 嵌套 function; function_call / function_call_output
B 组 Responses 响应侧: OpenAI tool_calls -> output[] function_call
C 组 Gemini 请求侧: functionDeclarations -> tools; toolConfig 模式; functionCall/functionResponse
D 组 Gemini 响应侧: tool_calls -> parts[] functionCall
E 组 Ollama 请求/响应侧: tools 与 tool_calls 原样往返
F 组 回归: 不带工具时纯文本行为不变
"""
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for p in (ROOT, os.path.join(ROOT, "shared")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core import protocols as P                            # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=None):
    if cond:
        PASS.append(name)
        print("PASS", name)
    else:
        FAIL.append(name)
        print("FAIL", name, "" if detail is None else repr(detail)[:400])


OPENAI_TOOLCALL = {
    "choices": [{
        "message": {
            "role": "assistant", "content": None,
            "tool_calls": [{
                "id": "call_abc123", "type": "function",
                "function": {"name": "get_weather",
                             "arguments": "{\"city\": \"天津\"}"},
            }],
        },
        "finish_reason": "tool_calls",
    }],
    "usage": {"prompt_tokens": 12, "completion_tokens": 7},
}

# ---------------------------------------------------------------- A
req = P.to_openai({
    "model": "auto",
    "input": [
        {"role": "user", "content": [{"type": "input_text", "text": "天津天气"}]},
        {"type": "function_call", "call_id": "call_1", "name": "get_weather",
         "arguments": "{\"city\":\"天津\"}"},
        {"type": "function_call_output", "call_id": "call_1", "output": "晴 3 度"},
    ],
    "tools": [{"type": "function", "name": "get_weather",
               "description": "查天气",
               "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}],
    "tool_choice": {"type": "function", "name": "get_weather"},
}, "responses")

check("A1 扁平 tools 转成嵌套 function",
      req.get("tools") == [{"type": "function", "function": {
          "name": "get_weather", "description": "查天气",
          "parameters": {"type": "object", "properties": {"city": {"type": "string"}}}}}],
      req.get("tools"))
check("A2 tool_choice 指定函数",
      req.get("tool_choice") == {"type": "function", "function": {"name": "get_weather"}},
      req.get("tool_choice"))
msgs = req.get("messages") or []
check("A3 function_call 转 assistant.tool_calls",
      any(m.get("role") == "assistant" and (m.get("tool_calls") or [{}])[0]
          .get("function", {}).get("name") == "get_weather" for m in msgs), msgs)
check("A4 function_call_output 转 role=tool",
      any(m.get("role") == "tool" and m.get("tool_call_id") == "call_1"
          and m.get("content") == "晴 3 度" for m in msgs), msgs)

req2 = P.to_openai({"model": "auto", "input": "hi",
                    "tools": [{"type": "function", "name": "f"}],
                    "tool_choice": "auto"}, "responses")
check("A5 tool_choice 字符串直通", req2.get("tool_choice") == "auto", req2.get("tool_choice"))

# ---------------------------------------------------------------- B
resp = P.from_openai(OPENAI_TOOLCALL, "responses", model="auto")
out = (resp.get("output") or [{}])[0]
check("B1 output[0] 是 function_call", out.get("type") == "function_call", out)
check("B2 参数原样字符串透传",
      out.get("arguments") == "{\"city\": \"天津\"}" and out.get("name") == "get_weather",
      out)
check("B3 call_id 与 id 一致", out.get("call_id") == out.get("id"), out)

# ---------------------------------------------------------------- C
req = P.to_openai({
    "contents": [
        {"role": "user", "parts": [{"text": "天津天气"}]},
        {"role": "model", "parts": [{"functionCall": {"name": "get_weather",
                                                     "args": {"city": "天津"}}}]},
        {"role": "user", "parts": [{"functionResponse": {"name": "get_weather",
                                                        "response": {"temp": 3}}}]},
    ],
    "tools": [{"functionDeclarations": [{"name": "get_weather",
                                         "description": "查天气",
                                         "parameters": {"type": "object"}}]}],
    "toolConfig": {"functionCallingConfig": {"mode": "ANY"}},
}, "gemini")

check("C1 functionDeclarations 转 tools",
      (req.get("tools") or [{}])[0].get("function", {}).get("name") == "get_weather",
      req.get("tools"))
check("C2 toolConfig ANY -> required", req.get("tool_choice") == "required",
      req.get("tool_choice"))
gmsgs = req.get("messages") or []
check("C3 functionCall 转 assistant.tool_calls 且 args 是 JSON 字符串",
      any(m.get("role") == "assistant" and json.loads(
          (m.get("tool_calls") or [{}])[0].get("function", {}).get("arguments", "{}")
      ).get("city") == "天津" for m in gmsgs), gmsgs)
check("C4 functionResponse 转 role=tool",
      any(m.get("role") == "tool" and "temp" in str(m.get("content")) for m in gmsgs),
      gmsgs)
check("C5 用户正文仍在", any(m.get("role") == "user" and m.get("content") == "天津天气"
                            for m in gmsgs), gmsgs)

# ---------------------------------------------------------------- D
resp = P.from_openai(OPENAI_TOOLCALL, "gemini", model="gemini-x")
parts = (((resp.get("candidates") or [{}])[0].get("content") or {}).get("parts") or [])
check("D1 parts 里出现 functionCall",
      any("functionCall" in p and p["functionCall"]["name"] == "get_weather"
          for p in parts), parts)
check("D2 args 是对象而不是字符串",
      any("functionCall" in p and isinstance(p["functionCall"]["args"], dict)
          and p["functionCall"]["args"].get("city") == "天津" for p in parts), parts)

# ---------------------------------------------------------------- E
req = P.to_openai({
    "model": "auto",
    "messages": [
        {"role": "user", "content": "天津天气"},
        {"role": "assistant", "content": "",
         "tool_calls": [{"function": {"name": "get_weather",
                                      "arguments": {"city": "天津"}}}]},
        {"role": "tool", "content": "晴 3 度", "tool_call_id": "call_1"},
    ],
    "tools": [{"type": "function", "function": {"name": "get_weather"}}],
}, "ollama")

check("E1 ollama tools 原样保留", (req.get("tools") or [{}])[0].get("type") == "function",
      req.get("tools"))
check("E2 assistant.tool_calls 不丢",
      any(m.get("tool_calls") for m in (req.get("messages") or [])), req.get("messages"))
check("E3 tool 消息的 tool_call_id 不丢",
      any(m.get("tool_call_id") == "call_1" for m in (req.get("messages") or [])),
      req.get("messages"))

resp = P.from_openai(OPENAI_TOOLCALL, "ollama", model="qwen")
check("E4 ollama 响应的 message.tool_calls",
      (((resp.get("message") or {}).get("tool_calls") or [{}])[0]
       .get("function", {}).get("name")) == "get_weather", resp.get("message"))

# ---------------------------------------------------------------- F
plain = {"choices": [{"message": {"role": "assistant", "content": "你好"},
                      "finish_reason": "stop"}],
         "usage": {"prompt_tokens": 3, "completion_tokens": 2}}
r = P.from_openai(plain, "responses")
check("F1 responses 纯文本仍是 message 输出",
      r["output"][0]["type"] == "message"
      and r["output"][0]["content"][0]["text"] == "你好", r["output"][0])
r = P.from_openai(plain, "gemini")
check("F2 gemini 纯文本仍是 text part",
      r["candidates"][0]["content"]["parts"] == [{"text": "你好"}], r["candidates"][0])
r = P.from_openai(plain, "ollama")
check("F3 ollama 纯文本不带 tool_calls",
      r["message"]["content"] == "你好" and "tool_calls" not in r["message"], r["message"])

req = P.to_openai({"model": "auto", "input": "hi"}, "responses")
check("F4 无工具时不产生 tools 字段", "tools" not in req, req)

print("\n%d passed, %d failed" % (len(PASS), len(FAIL)))
sys.exit(1 if FAIL else 0)