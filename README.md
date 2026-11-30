# EnhancedGatewaysPlus

多网关 AI 服务能力聚合项目：把文本 / 图像 / 视频 / TTS 等多个免费与自建上游池化成 OpenAI 兼容的本地网关，统一由控制面板管理。

## 目录

| 目录 | 说明 |
|---|---|
| `llm/` | 文本对话网关（`free-llm-gateway.py`，端口 8797） |
| `image/` | 图像生成网关（8798） |
| `video/` | 视频生成网关（8799） |
| `tts/` | 语音合成网关（8796） |
| `shared/` | 公共模块（凭证管理、额度计数、能力路由等） |
| `core/` | 端口 / 路由核心 |
| `control-panel/` | Web 控制面板（8897） |
| `config/`, `examples/` | 配置与示例 |
| `docs/` | 设计说明与交付文档 |
| `scripts/`, `tools/`, `tests/` | 启动脚本、工具、自测 |

## 快速开始

1. 复制 `shared/env.template.bat` 为 `shared/env.local.bat`，填入你自己的 API Key。
   **不要提交 `env.local.bat`**（已在 `.gitignore` 中排除）。
2. 双击 `llm/start-llm.bat` 启动文本网关；其余网关同理。
3. 打开控制面板 `http://127.0.0.1:8897`。

## 安全说明

- 本仓库不包含任何真实 API Key、凭证文件、运行时统计或日志。
- 所有密钥通过 `shared/env.local.bat`（本地、未入库）或 DPAPI 加密的凭证池读取。
- 配置中的 `api_key_env` 字段只是**环境变量名**，不是密钥值。
- 路径中的用户名已替换为 `<USER>` 占位符。

## 能力路由（P14/P15/P16）

- `model=auto`：网关按内容预估输出需求（`shared/need_estimate.py`），从候选池挑输出上限装得下的模型。
- 点名模型装不下时安全降级；全部装不下返回 413。
- `X-EG-Long-Output: 1`：长输出分段生成后拼接，usage 累加。
- 超时 / 未知 4xx 按连续次数递进冷却，成功即清零；`GET /admin/streaks` 可查看。
