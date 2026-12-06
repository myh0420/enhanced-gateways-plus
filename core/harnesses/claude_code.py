# -*- coding: utf-8 -*-
"""
core/harnesses/claude_code.py -- Claude Code CLI 适配器

关键点 (借鉴 FCC 修过的坑):
  Claude Code 启动时会把 settings 文件里的 env 块叠加到进程环境上。
  若用户 settings 里残留了旧的 ANTHROPIC_BASE_URL / ANTHROPIC_AUTH_TOKEN,
  请求会绕过本网关直连别处。注入 CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST=1
  让 Claude Code 以进程环境为准, 忽略设置文件里的 provider/端点/认证值。

协议走现有 protocols.py 的 anthropic 分支, 不用改协议层。
"""
from .base import HarnessAdapter, HarnessCapabilities, header


class ClaudeCodeHarness(HarnessAdapter):
    name = "claude-code"
    protocol = "anthropic"
    capabilities = frozenset({
        HarnessCapabilities.STREAM,
        HarnessCapabilities.TOOL_USE,
        HarnessCapabilities.INTERLEAVED_THINKING,
        HarnessCapabilities.IMAGE_INPUT,
    })
    env_base_url_keys = ("ANTHROPIC_BASE_URL",)
    env_api_key_keys = ("ANTHROPIC_AUTH_TOKEN",)
    managed_flags = {
        "CLAUDE_CODE_PROVIDER_MANAGED_BY_HOST": "1",
        # 清掉常见的旧认证变量, 防止与 AUTH_TOKEN 冲突时被客户端优先采用
        "ANTHROPIC_API_KEY": "",
    }

    def detect(self, headers=None, payload=None, path=None):
        ua = header(headers, "user-agent").lower()
        # 真实 UA 是 "claude-cli/2.0.x (external, cli)" —— 只匹配 "claude-code"
        # 会一个都认不出来 (2026-12-06 实测确认), 故同时认 claude-cli/claude_code。
        if any(k in ua for k in ("claude-code", "claude_code", "claude-cli")):
            return True
        app = header(headers, "x-app").lower()
        if "claude" in app:
            return True
        p = (path or "").split("?", 1)[0]
        if p.rstrip("/").endswith("/v1/messages") and header(headers, "anthropic-version"):
            return True
        return False


HARNESS = ClaudeCodeHarness()
