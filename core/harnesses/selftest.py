# -*- coding: utf-8 -*-
"""P0 harness 适配层自测。运行: python -m core.harnesses.selftest"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))

from core import harnesses as H
from core import protocols as P

fail = []


def check(cond, label):
    print(("  OK  " if cond else "  FAIL") + "  " + label)
    if not cond:
        fail.append(label)


print("== P0 harness 适配层自测 ==")
reg = H.registry()
check(set(reg) == {"claude-code", "cline", "codex"}, "注册表含三个 harness")
check(reg["claude-code"].protocol == "anthropic", "Claude Code 走 anthropic 协议")
check(reg["cline"].protocol == "openai", "Cline 走 openai 协议")
check(reg["codex"].protocol == "responses", "Codex 走 responses 协议")
check("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST" in H.CLAUDE_CODE.managed_flags,
      "Claude Code 有 managed 覆盖开关")

print("-- 请求识别 --")
cc = H.detect(headers={"User-Agent": "claude-code/2.0"}, path="/v1/messages")
check(cc is not None and cc.name == "claude-code", "识别 claude-code UA")
cl = H.detect(headers={"x-vscode-extension": "cline"}, path="/v1/chat/completions")
check(cl is not None and cl.name == "cline", "识别 cline 扩展头")
cx = H.detect(headers={"user-agent": "codex_cli_rs/1.0"}, path="/v1/responses")
check(cx is not None and cx.name == "codex", "识别 codex UA")
check(H.detect(headers={}, path="/v1/responses").name == "codex", "/responses 路径归 codex")
check(H.detect(headers={}, path="/v1/chat/completions") is None, "普通请求不误判")

print("-- 环境变量注入与还原 --")
before_keys = {k: os.environ.get(k) for k in
               ("ANTHROPIC_BASE_URL", "ANTHROPIC_AUTH_TOKEN",
                "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST", "OPENAI_BASE_URL", "OPENAI_API_KEY")}
snap = H.apply("claude-code", "http://127.0.0.1:8797", "sk-test")
check(os.environ.get("ANTHROPIC_BASE_URL") == "http://127.0.0.1:8797", "BASE_URL 已注入")
check(os.environ.get("ANTHROPIC_AUTH_TOKEN") == "sk-test", "TOKEN 已注入")
check(os.environ.get("CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST") == "1", "managed 开关已注入")
check(os.environ.get("ANTHROPIC_API_KEY") == "", "旧 ANTHROPIC_API_KEY 已清空")
H.restore(snap)
after_keys = {k: os.environ.get(k) for k in before_keys}
check(before_keys == after_keys, "restore 完整还原环境")

print("-- 与协议层对齐 --")
payload = {"model": "x", "messages": [{"role": "user", "content": "hi"}], "stream": True}
u = P.to_openai(payload, "anthropic", "/v1/messages")
check(u.get("_eg_protocol") == "anthropic" and u.get("stream") is True,
      "anthropic 请求转 OpenAI 保流标记")
check(P.detect_protocol("/v1/chat/completions") == "openai", "cline 路径走 openai 识别")

print("-- 描述清单 --")
d = H.describe_all()
check(all("capabilities" in v and v["capabilities"] for v in d.values()),
      "三个 harness 均有能力标记")

print()
print("结果: %s" % ("全部通过" if not fail else "失败 %d 项: %s" % (len(fail), fail)))
sys.exit(1 if fail else 0)
