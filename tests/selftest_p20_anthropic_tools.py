# -*- coding: utf-8 -*-
"""tests/selftest_p20_anthropic_tools.py -- 批 4 (编码 agent 补全) 回归自测

覆盖：
  A. Anthropic 请求 -> OpenAI：tools / tool_choice / assistant.tool_use / user.tool_result
  B. OpenAI 响应 -> Anthropic：tool_use 内容块 + stop_reason=tool_use
  C. 非流式包装成 SSE 时也要带 tool_use 块（旧代码只发 text）
  D. 流式直转 AnthropicStreamTranslator：首字即下发、工具参数分片、停止原因
  E. 编码 agent 的 tools 被压缩策略丢弃时必须报错（tools-required），普通请求照旧丢弃
  F. harness 识别接进主流程所需的 detect() 结果

用法: python tests/selftest_p20_anthropic_tools.py
退出码 0 = 全通过。
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
for p in (ROOT, os.path.join(ROOT, "shared"), os.path.join(ROOT, "llm")):
    if p not in sys.path:
        sys.path.insert(0, p)

from core import protocols as P          # noqa: E402
from core import harnesses as H         # noqa: E402

PASS, FAIL = [], []


def check(name, cond, detail=""):
    if cond:
        PASS.append(name)
        print("  [ok] %s" % name)
    else:
        FAIL.append(name)
        print("  [FAIL] %s %s" % (name, str(detail)[:400]))


def anthropic_req():
    return {
        "model": "auto",
        "system": "你是编码助手",
        "max_tokens": 1024,
        "tools": [{
            "name": "Read",
            "description": "读取文件",
            "input_schema": {"type": "object",
                             "properties": {"path": {"type": "string"}},
                             "required": ["path"]},
        }, {
            "name": "Edit",
            "description": "改文件",
            "input_schema": {"type": "object", "properties": {}},
        }],
        "tool_choice": {"type": "any"},
        "messages": [
            {"role": "user", "content": [{"type": "text", "text": "读一下 a.py"}]},
            {"role": "assistant", "content": [
                {"type": "text", "text": "我看看"},
                {"type": "tool_use", "id": "toolu_1", "name": "Read",
                 "input": {"path": "a.py"}},
            ]},
            {"role": "user", "content": [
                {"type": "tool_result", "tool_use_id": "toolu_1",
                 "content": [{"type": "text", "text": "print(1)"}]},
                {"type": "text", "text": "继续"},
            ]},
        ],
    }


def main():
    # ---------------- A 请求映射
    o = P.to_openai(anthropic_req(), "anthropic", "/v1/messages")
    tools = o.get("tools") or []
    check("A1 tools 数量", len(tools) == 2, tools)
    check("A2 第一个工具转成 function 结构",
          tools and tools[0]["type"] == "function"
          and tools[0]["function"]["name"] == "Read"
          and tools[0]["function"]["parameters"]["properties"]["path"]["type"] == "string",
          tools[:1])
    check("A3 tool_choice any -> required", o.get("tool_choice") == "required",
          o.get("tool_choice"))
    msgs = o.get("messages") or []
    roles = [m.get("role") for m in msgs]
    check("A4 消息角色顺序 system,user,assistant,tool,user",
          roles == ["system", "user", "assistant", "tool", "user"], roles)
    asst = next((m for m in msgs if m.get("role") == "assistant"), {})
    tc = (asst.get("tool_calls") or [None])[0]
    check("A5 assistant.tool_use -> tool_calls",
          bool(tc) and tc["function"]["name"] == "Read"
          and json.loads(tc["function"]["arguments"]) == {"path": "a.py"}, tc)
    tool_msg = next((m for m in msgs if m.get("role") == "tool"), {})
    check("A6 tool_result -> role=tool 且带 tool_call_id",
          tool_msg.get("tool_call_id") == "toolu_1"
          and tool_msg.get("content") == "print(1)", tool_msg)

    # tool_choice 为指定工具时
    r2 = anthropic_req()
    r2["tool_choice"] = {"type": "tool", "name": "Edit"}
    o2 = P.to_openai(r2, "anthropic")
    check("A7 tool_choice tool -> function",
          o2.get("tool_choice") == {"type": "function", "function": {"name": "Edit"}},
          o2.get("tool_choice"))

    # ---------------- B 响应映射
    oa = {
        "id": "chatcmpl-1", "object": "chat.completion", "model": "m",
        "choices": [{"index": 0, "finish_reason": "tool_calls", "message": {
            "role": "assistant", "content": "先读文件",
            "tool_calls": [{"id": "call_9", "type": "function",
                            "function": {"name": "Read",
                                         "arguments": "{\"path\": \"b.py\"}"}}]}}],
        "usage": {"prompt_tokens": 11, "completion_tokens": 7},
    }
    an = P.from_openai(oa, "anthropic", model="m")
    blocks = an.get("content") or []
    check("B1 响应含 text + tool_use 两个块",
          [b.get("type") for b in blocks] == ["text", "tool_use"], blocks)
    tu = blocks[-1] if blocks else {}
    check("B2 tool_use 的 input 已反序列化",
          tu.get("input") == {"path": "b.py"} and tu.get("id") == "call_9", tu)
    check("B3 stop_reason=tool_use", an.get("stop_reason") == "tool_use",
          an.get("stop_reason"))
    check("B4 usage 正确", an["usage"] == {"input_tokens": 11, "output_tokens": 7},
          an.get("usage"))

    # 纯文本时不应出现 tool_use
    oa2 = {"choices": [{"finish_reason": "stop",
                        "message": {"role": "assistant", "content": "好了"}}],
           "usage": {"prompt_tokens": 1, "completion_tokens": 1}}
    an2 = P.from_openai(oa2, "anthropic")
    check("B5 纯文本响应 stop_reason=end_turn",
          an2.get("stop_reason") == "end_turn"
          and [b.get("type") for b in an2["content"]] == ["text"], an2)

    # ---------------- C 非流式包装成 SSE
    sse = P.anthropic_sse(oa, "m").decode("utf-8")
    check("C1 SSE 里有 tool_use 块开始",
          "content_block_start" in sse and '"type": "tool_use"' in sse, sse[:400])
    check("C2 SSE 里有 input_json_delta",
          "input_json_delta" in sse and "b.py" in sse, "")
    check("C3 SSE stop_reason=tool_use", '"stop_reason": "tool_use"' in sse, "")

    # ---------------- D 流式直转
    tr = P.AnthropicStreamTranslator("m")
    out = tr.start().decode("utf-8")
    check("D1 先发 message_start", "event: message_start" in out, out[:200])
    # 文本分片
    out = tr.feed({"choices": [{"delta": {"content": "你"}}]}).decode("utf-8")
    check("D2 首片文本立即下发 text_delta",
          "text_delta" in out and '"text": "你"' in out, out[:300])
    out += tr.feed({"choices": [{"delta": {"content": "好"}}]}).decode("utf-8")
    check("D3 同一文本块不重复开块", out.count("event: content_block_start") == 1, out)
    # 工具调用: 首片只有 id+name, 参数随后分片
    f1 = tr.feed({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "call_x", "type": "function",
         "function": {"name": "Read", "arguments": ""}}]}}]}).decode("utf-8")
    check("D4 工具块以 tool_use 打开",
          "content_block_start" in f1 and '"type": "tool_use"' in f1
          and '"id": "call_x"' in f1, f1[:400])
    check("D5 打开工具块前先关闭文本块", "content_block_stop" in f1, f1[:400])
    f2 = tr.feed({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "{\"path\":"}}]}}]}).decode("utf-8")
    f3 = tr.feed({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": " \"a.py\"}"}}]}}]}).decode("utf-8")
    check("D6 参数以 input_json_delta 分片下发",
          "input_json_delta" in f2 and "input_json_delta" in f3
          and "a.py" in f3, (f2, f3))
    fin = tr.feed({"choices": [{"delta": {}, "finish_reason": "tool_calls"}]}).decode("utf-8")
    fin += tr.finish().decode("utf-8")
    check("D7 结束时关闭块 + stop_reason=tool_use",
          "content_block_stop" in fin and '"stop_reason": "tool_use"' in fin
          and "message_stop" in fin, fin[-600:])
    check("D8 只收尾一次（重复 finish 不再输出）", tr.finish() == b"", "")

    # 参数先到、id/name 后到的乱序场景
    tr2 = P.AnthropicStreamTranslator("m")
    tr2.start()
    a = tr2.feed({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "function": {"arguments": "{\"p\":1}"}}]}}]}).decode("utf-8")
    b = tr2.feed({"choices": [{"delta": {"tool_calls": [
        {"index": 0, "id": "call_y", "function": {"name": "Edit"}}]}}]}).decode("utf-8")
    check("D9 id/name 后到时不丢已到参数",
          a.strip() == "" and "call_y" in b and '{\\"p\\":1}' in b.replace(" ", ""),
          (a, b))

    # ---------------- E 编码 agent 不许静默丢 tools
    import free_llm_gateway as G
    big = "x" * 8000
    payload = {
        "model": "local-coder",
        "messages": [{"role": "system", "content": big},
                     {"role": "user", "content": "hi"}],
        "tools": [{"type": "function", "function": {
            "name": "Read", "description": big,
            "parameters": {"type": "object", "properties": {}}}}],
    }
    acts_agent = G._fit_local_payload(json.loads(json.dumps(payload)), 300, agent=True)
    check("E1 agent 请求命中 tools-required", "tools-required" in acts_agent, acts_agent)
    p_agent = json.loads(json.dumps(payload))
    G._fit_local_payload(p_agent, 300, agent=True)
    check("E2 agent 请求的 tools 必须还在", bool(p_agent.get("tools")), p_agent.keys())

    p_plain = json.loads(json.dumps(payload))
    acts_plain = G._fit_local_payload(p_plain, 300, agent=False)
    check("E3 普通请求仍按原逻辑丢 tools",
          "tools-drop" in acts_plain and not p_plain.get("tools"), acts_plain)

    # ---------------- F harness 识别
    h1 = H.detect(headers={"User-Agent": "claude-cli/2.0.1 (external, cli)"},
                  payload={}, path="/v1/messages")
    check("F1 Claude Code UA 能识别", h1 is not None and h1.name == "claude-code",
          h1)
    h2 = H.detect(headers={"User-Agent": "curl/8"}, payload={"messages": []},
                  path="/v1/chat/completions")
    check("F2 普通 curl 不误判", h2 is None, h2)

    # 线上 headers 是 http.client.HTTPMessage (email 结构, 不是 dict)。
    # 之前只认 dict, 真实请求的 UA 永远取不到, harness 一直识别失败。
    from email.message import Message
    m = Message()
    m["User-Agent"] = "claude-cli/2.0.1 (external, cli)"
    m["anthropic-version"] = "2023-06-01"
    h3 = H.detect(headers=m, payload={}, path="/v1/messages")
    check("F3 HTTPMessage 类型的 headers 也能识别",
          h3 is not None and h3.name == "claude-code", h3)
    check("F4 header() 对 HTTPMessage 大小写不敏感",
          H.header(m, "user-agent").startswith("claude-cli"), H.header(m, "user-agent"))

    # ---------------- G 缓存 key 必须区分工具集
    from core.cache import ResponseCache as Cache
    base = {"model": "auto", "messages": [{"role": "user", "content": "查天气"}],
            "max_tokens": 100}
    k1 = Cache.make_key("llm", dict(base))
    k2 = Cache.make_key("llm", dict(base, tools=[{"type": "function", "function": {
        "name": "get_weather", "parameters": {"type": "object"}}}]))
    k3 = Cache.make_key("llm", dict(base, tools=[{"type": "function", "function": {
        "name": "get_time", "parameters": {"type": "object"}}}]))
    check("G1 无工具与有工具的 key 不同", k1 != k2, (k1, k2))
    check("G2 不同工具集的 key 不同", k2 != k3, (k2, k3))
    check("G3 完全相同的请求仍复用同一 key",
          Cache.make_key("llm", dict(base)) == k1, "")

    print("\n===== %d passed, %d failed =====" % (len(PASS), len(FAIL)))
    if FAIL:
        print("失败项: " + ", ".join(FAIL))
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())