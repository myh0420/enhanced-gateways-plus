# -*- coding: utf-8 -*-
"""
core/harnesses/codex.py -- Codex CLI 适配器

Codex 新版默认走 OpenAI Responses API (/v1/responses), 依赖 P1 新增的
responses 协议转换。这里注入 OPENAI_BASE_URL / OPENAI_API_KEY, 并让
managed 开关压住客户端配置里残留的端点/密钥。

能力声明: stream + tool_use。Responses 的推理块 (reasoning) 本层未做
完整语义映射, 故不声明 interleaved_thinking, 交由上层按需降级。
"""
from .base import HarnessAdapter, HarnessCapabilities, header


class CodexHarness(HarnessAdapter):
    name = "codex"
    protocol = "responses"
    capabilities = frozenset({
        HarnessCapabilities.STREAM,
        HarnessCapabilities.TOOL_USE,
    })
    env_base_url_keys = ("OPENAI_BASE_URL",)
    env_api_key_keys = ("OPENAI_API_KEY",)
    managed_flags = {
        "CODEX_PROVIDER_MANAGED_BY_HOST": "1",
        # Codex 也读 OPENAI_API_BASE, 一并覆盖避免双变量冲突
        "OPENAI_API_BASE": "",
    }

    def detect(self, headers=None, payload=None, path=None):
        ua = header(headers, "user-agent").lower()
        if "codex" in ua:
            return True
        p = (path or "").split("?", 1)[0]
        if p.rstrip("/").endswith("/responses"):
            # /responses 路径是 responses 协议的强特征; 若其他 harness 也用它,
            # 需要在 __init__ 注册表里把 codex 放在后面, 由前置 detect 优先匹配
            return True
        return False


HARNESS = CodexHarness()
