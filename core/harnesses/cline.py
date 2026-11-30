# -*- coding: utf-8 -*-
"""
core/harnesses/cline.py -- Cline (VSCode 扩展) 适配器

Cline 支持 OpenAI Compatible 模式, 走现有 /v1/chat/completions 即可。
它读 OPENAI_BASE_URL / OPENAI_API_KEY 两个环境变量; 这两项也常被
VSCode 的 settings.json 覆盖, 因此同样用 managed 思路处理。

不做工具调用的开箱保证: Cline 的工具循环依赖它的系统提示与工具描述,
本层只保证连接与流式, 能力标记如实声明 tool_use=True 交由上层决策。
"""
from .base import HarnessAdapter, HarnessCapabilities, header


class ClineHarness(HarnessAdapter):
    name = "cline"
    protocol = "openai"
    capabilities = frozenset({
        HarnessCapabilities.STREAM,
        HarnessCapabilities.TOOL_USE,
    })
    env_base_url_keys = ("OPENAI_BASE_URL",)
    env_api_key_keys = ("OPENAI_API_KEY",)
    managed_flags = {
        "CLINE_PROVIDER_MANAGED_BY_HOST": "1",
        # 清掉 Azure 风格残留, 避免 Cline 误切到 Azure 端点
        "AZURE_OPENAI_ENDPOINT": "",
        "AZURE_OPENAI_API_KEY": "",
    }

    def detect(self, headers=None, payload=None, path=None):
        ua = header(headers, "user-agent").lower()
        if "cline" in ua:
            return True
        ext = header(headers, "x-vscode-extension").lower()
        if "cline" in ext:
            return True
        return False


HARNESS = ClineHarness()
