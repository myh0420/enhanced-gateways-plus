# LFM3-Omni-2B 接入 EnhancedGatewaysPlus

> 落定日期：2026-11-27
> 目标：用统一的 `127.0.0.1:8797/v1` 调本地 LFM3-Omni-2B，`model` 名直接用 `lfm3-omni-2b`。

## 1. 结论

| 通道 | 地址 | model 名 | 状态 |
|---|---|---|---|
| 文本·经网关（推荐） | `http://127.0.0.1:8797/v1` | `lfm3-omni-2b` | 已验证（非流式 + 流式） |
| 文本·直连本地 | `http://127.0.0.1:5894/v1` | `lfm3-omni-2b` | 已验证 |
| **语音合成·经 TTS 网关** | `http://127.0.0.1:8796/v1/audio/speech` | `lfm3-omni-2b` | 已验证（mp3 / wav，中英文） |
| WorkBuddy 自定义模型 | `http://127.0.0.1:8797/v1` 或 `:5894/v1` | `lfm3-omni-2b` / `lfm3-omni-2b-direct` | 已写入 `models.json` |

网关侧归属确证日志：

```
stream-pin: lfm3-omni-2b pinned first (1/267 candidates)
STREAM via local-lfm3::lfm3-omni-2b::local
OK via local-lfm3::lfm3-omni-2b::local (user-specified)
```

## 2. 资产位置

| 项 | 路径 |
|---|---|
| 主权重 (1048.7 MB) | `E:\<USER>\AI\Models\LFM3-Omni-2B\LFM3-Omni-2B-Q4_K_M.gguf` |
| 视觉/音频投影 (278.1 MB) | `E:\<USER>\AI\Models\LFM3-Omni-2B\mmproj-LFM3-Omni-2B-Q4_K_M.gguf` |
| llama.cpp CUDA 构建 | `E:\<USER>\AI\llama.cpp\build-cuda\bin\llama-server.exe` |
| CUDA 12.6 运行时 | `E:\<USER>\AI\CUDA\v12.6\bin` |
| 本地服务启动脚本 | `E:\<USER>\AI\EnhancedGatewaysPlus\scripts\start-lfm3-omni.bat` |

## 3. 启动 / 停止（已并入一键脚本）

本地模型已接进四个启停脚本，**不用再单独点一次**：

| 操作 | 脚本 | 行为 |
|---|---|---|
| 启动核心 | `scripts\启动核心网关.bat` | 先起 5894 本地模型 → 等它就绪 → 再起 LLM/图像/视频/TTS/面板 |
| 停止核心 | `scripts\停止核心网关.bat` | 一并关闭 5894，并关掉本地模型的包装窗口 |
| 启动全部 | `scripts\启动所有网关.bat` | ComfyUI → 适配器 → 视频 → **本地模型 + 等就绪** → LLM → 图像 → TTS → 面板 |
| 停止全部 | `scripts\停止所有网关.bat` | 一并关闭 5894，并关掉本地模型的包装窗口 |

要点：

- 本地模型**总是先于 LLM 网关启动**，并用 `:wait_port` 等端口真正 LISTENING（最多约 35 秒），避免首个请求打到还没加载完的上游。
- 端口可通过环境变量 `LFM3_PORT` 覆盖，默认 `5894`（与 `KOKORO_PORT` 同一写法）。
- 单独调试时仍可双击 `scripts\start-lfm3-omni.bat`；已在运行时它会自动跳过并关窗，不会堆积窗口。
- 本地 llama-server **没有 keepalive 循环**，所以停止时不需要写 `.stop-gateway` 哨兵，直接杀端口即可。

## 4. 调用方式

非流式：

```bash
curl http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"lfm3-omni-2b","messages":[{"role":"user","content":"你好"}]}'
```

流式：

```bash
curl -N http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"lfm3-omni-2b","messages":[{"role":"user","content":"你好"}],"stream":true}'
```

WorkBuddy 自定义模型填 `http://127.0.0.1:8797/v1`，model 填 `lfm3-omni-2b`。

## 5. 配置改动（两处）

### 5.1 `llm/gateway-config.json` 新增分组

```json
{
  "name": "local-lfm3",
  "base_url": "http://127.0.0.1:5894/v1",
  "kind": "openai",
  "endpoint": "/chat/completions",
  "request_timeout_sec": 180,
  "managed": false,
  "pin_exact_on_stream": true,
  "credentials": [{ "id": "local", "value": "", "order": 0, "fallback_to_next_model": false }],
  "accept_capabilities": ["text"],
  "members": [
    { "model": "lfm3-omni-2b", "vision": false, "tools": false, "ctx": 32768,
      "reasoning": false, "order": 9999, "manual": true, "pinned": true,
      "capabilities": ["text"] }
  ],
  "enabled": true
}
```

关键字段理由：

- `managed: false` —— 跳过健康巡检，避免网关定期向本地模型发探测请求。
- `order: 9999` + `vision: false` —— 候选排序里沉到最底，**只在显式指定 `model` 时命中**，不抢兜底链。
- `manual/pinned` —— 防止自动同步把成员删掉。
- `pin_exact_on_stream: true` —— 见 5.2。

备份：`llm/gateway-config.json.bak-local-lfm3-20261127-005514`

### 5.2 `llm/free_llm_gateway.py` 流式钉定补丁

**问题**：非流式分支有「用户指定模型 → 精确匹配」逻辑，流式分支（`_handle_stream`）漏了，只按轮转顺序取候选。所以流式请求 `lfm3-omni-2b` 会被任意候选（实测 glm-5.3）接管。

**修法**：在 `_handle_stream` 的轮转重排之后插入按组开关的钉定，约 12 行：

```python
_um2 = (payload or {}).get("model")
if _um2:
    _pin = [m for m in candidates
            if m.get("model") == _um2
            and (m.get("_group") or {}).get("pin_exact_on_stream")]
    if _pin:
        _pin_ids = {id(m) for m in _pin}
        candidates = _pin + [m for m in candidates if id(m) not in _pin_ids]
```

**零副作用保证**：只有声明 `pin_exact_on_stream: true` 的组才生效，其余 14 个组的流式行为与改动前一致。

备份：`llm/free_llm_gateway.py.bak-pin-stream-20261127-005613`
回滚：`copy llm\free_llm_gateway.py.bak-pin-stream-20261127-005613 llm\free_llm_gateway.py`

### 5.3 四个启停脚本（已并入一键启停）

| 脚本 | 改动 |
|---|---|
| `scripts\启动核心网关.bat` | 新增 `LFM3_PORT=5894` 默认值；在 LLM 网关之前 `call :launch 5894` + `call :wait_port 5894 14`；新增 `:wait_port` / `:wait_once` 子程序；标题栏加一行说明 |
| `scripts\停止核心网关.bat` | 端口清理列表加入 `%LFM3_PORT%`；新增按窗口标题关闭包装窗口 `taskkill /f /fi "WINDOWTITLE eq LFM3-Omni-2B*"` |
| `scripts\启动所有网关.bat` | 同核心启动逻辑，插在 LLM 网关之前；新增 `goto :eof` + `:wait_port` 子程序 |
| `scripts\停止所有网关.bat` | 端口清理列表加入 `%LFM3_PORT%`；同一键关窗逻辑 |

备份：同目录 `*.bak-lfm3-20261127-010033`（四个脚本各一份，另含 `start-lfm3-omni.bat`）

**注意**：这四个脚本必须保持 **100% ASCII**（它们头部注释已写明原因：cmd 以 GBK 解析 .bat，中文路径会把命令行咬碎）。本次改动已逐字节校验，非 ASCII 行数为 0。

### 5.4 `tts/` TTS 网关（新增引擎类型）

| 文件 | 改动 |
|---|---|
| `tts/tts-gateway.py` | 新增 `_ffmpeg_exe()` / `_convert_from_wav()` / `_engine_llama_tts()`；`synthesize()` 与 `build_engines()` 各加一个 `llama-tts` 分支；`/v1/models` 的音色文案加一档 |
| `tts/tts-config.json` | 顶层加 `ffmpeg_path`；`sources` 首位插入 `lfm3-omni-local`（`type: llama-tts`） |

备份：`tts-config.json.bak-lfm3-*`。`tts-gateway.py` 未做文件级备份（改动是纯新增分支，回滚只需删掉 `llama-tts` 两个分支和三个新函数；配置里把 source 的 `enabled` 设 false 即可停用，不影响其他引擎）。

设计上刻意保持**零副作用**：现有 `openai` / `unrealspeech` / `edge-tts` 分支逻辑一行未动，新类型只有配置里显式写了 `"type": "llama-tts"` 才会进入。

## 6. 能力边界

| 能力 | 经网关 :8797 | 直连 :5894 | TTS 网关 :8796 | 说明 |
|---|---|---|---|---|
| 文本对话 | ✅ | ✅ | — | 已验证 |
| 流式 | ✅（需补丁） | ✅ | — | |
| **工具调用 (Function Calling)** | ✅ | ✅ | — | 已验证单轮与两轮闭环；流式为标准 `delta.tool_calls` 增量 |
| 并行工具调用 | ✅ | ✅ | — | 模板 `supports_parallel_tool_calls: true` |
| 图像输入 | ⚠️ 需把成员改 `vision: true` | ✅ | — | 改 true 后会被排到候选首位，影响兜底，慎改 |
| 语音合成 (TTS) | ❌ | ✅ `/v1/audio/speech` | ✅ | llama-server 原生实现了 OpenAI 兼容 `/v1/audio/speech` |
| 音色 | — | `female` / `male` | 同左（自动映射） | 模型只认这两个，`alloy` 之类会被 400 拒绝 |
| 输出格式 | — | `wav` / `pcm` | 任意（网关转码） | llama-server 不收 mp3，网关内部先要 wav 再用 ffmpeg 转 |

### 6.0.1 工具调用的实测证据

`/props` 的模板能力声明：

```json
{"supports_tools": true, "supports_tool_calls": true,
 "supports_parallel_tool_calls": true, "supports_object_arguments": true,
 "supports_preserve_reasoning": true, "supports_system_role": true}
```

两轮闭环实测（经 `:8797`）：

```
轮1  finish: tool_calls
     tool_calls: [{"name":"get_weather","arguments":"{\"city\":\"杭州\"}"}]
轮2  喂回 {"city":"杭州","temp_c":17,"condition":"多云"}
     finish: stop
     content: 杭州当前温度为 17°C，天气状况为 多云。
```

**为什么网关成员仍标 `tools: false`**：`tools` 在网关里只参与候选排序（`sort_key = -vision, -tools, -ctx, key_id, order`），**不作过滤、不剥字段**。标 true 会让这个 2B 模型在兜底时排到其他纯文本成员前面，抢掉兜底链。所以刻意保持 false —— 显式 `model: "lfm3-omni-2b"` 时精确匹配优先于排序，工具调用照常工作。实测用一个不存在的模型名打网关，兜底落到 `gpt-oss-20b`，未被本地抢占。

WorkBuddy 侧只认 `models.json` 里的 `supportsToolCall`，已改为 `true`，与网关成员标记无关。

## 6.1 TTS 网关接入（:8796）

llama-server 自带 OpenAI 兼容的 `POST /v1/audio/speech`，所以 TTS 网关只需新增一种引擎类型即可，**不必写适配器**。

**引擎链**（`tts/tts-config.json` 的 `sources` 顺序）：

```
lfm3-omni-local  ->  bosonai  ->  edge-tts  ->  kokoro
   (本地/免费)         (远端)       (兜底)      (本地兜底)
```

调用示例（对调用方完全透明，和原来调 TTS 网关一样）：

```bash
curl http://127.0.0.1:8796/v1/audio/speech \
  -H "Content-Type: application/json" \
  -d '{"input":"要念的中文","response_format":"mp3"}' -o out.mp3
```

服务端实际发生的事：

| 环节 | 行为 |
|---|---|
| 收到请求 | `response_format` 默认 mp3 |
| 调 llama-server | 固定改为 `response_format: wav`（mp3 会被拒）+ `lang: zh` + 音色映射 |
| 拿回 wav | 24 kHz / mono / s16 |
| 转码 | ffmpeg（`tts-config.json` 的 `ffmpeg_path`）把 wav 转 mp3 128k |
| 返回 | `audio/mpeg`，对调用方与外部 TTS 无差别 |

实测记录：

```
TTS 合成成功: engine=lfm3-omni-local bytes=98732 fmt=mp3
→ audio/mpeg  6.14s  24kHz mono 128kb/s
男声 wav 请求 → audio/wav  1.44s  24kHz mono s16
GET /v1/audio/speech 探测端点 → HTTP 200（finalize.py 的合成前探测不会 404）
```

想改回 edge-tts 优先：把 `tts-config.json` 里 `lfm3-omni-local` 那条移到 `edge-tts` 之后，或给它加 `"enabled": false`，重启 TTS 网关即可。

## 7. 排查

| 现象 | 原因 | 处理 |
|---|---|---|
| `llama-server` 秒退，退出码 `-1073741515` | 缺 CUDA 运行时 DLL | PATH 加 `E:\<USER>\AI\CUDA\v12.6\bin` |
| 网关卡在 `:8797` 返回 502 | 网关进程僵死 | 结束进程后重跑 `启动核心网关.bat` |
| 流式回复的 model 不是 `lfm3-omni-2b` | 补丁未生效或未重启网关 | 确认 `pin_exact_on_stream` 且已重启 |
| 网关里看不到 `lfm3-omni-2b` | 配置未重载 | 重启网关 |
| TTS 走了 edge-tts 而不是本地 | 5894 没起，或引擎链顺序被改 | 先起 `start-lfm3-omni.bat`；查 `/status` 里 `lfm3-omni-local` 是否 `active` |
| TTS 返回的 mp3 打不开 / 实际是 wav | ffmpeg 路径失效 | 检查 `tts-config.json` 的 `ffmpeg_path` 是否存在 |
| TTS 报 `HTTP 400 ... response_format` | 直连 5894 时传了 mp3 | llama-server 只收 `wav` / `pcm`，走 8796 让网关转码 |
| TTS 报 `HTTP 400 ... voice` | 传了 `alloy` 之类 OpenAI 音色 | 只能用 `female` / `male` |
| 本地模型没起时会等很久 | 连接被拒是毫秒级，不应长等 | 若单次超过 10 秒，查 5894 是否卡在 CUDA 初始化 |
| 工具调用不触发，模型只回文字 | `models.json` 的 `supportsToolCall` 是 false | 改为 true，**完全退出并重启 WorkBuddy** |
| 工具调用通了但参数乱填 | 2B 小模型的固有局限 | 工具描述写清楚、参数用 enum 收窄、一次只给少量工具 |
| 长对话报 context 超限 | `n_ctx=32768`，显存只剩约 1 GB 无法再调大 | 新开会话；要更大上下文需降 `-ngl` 或换大显存卡 |

