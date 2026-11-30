# Enhanced Gateways · 四网关 API 调用示例与参数详解

> 适用版本：core 1.2.0（2026-11-13）；TTS 网关章节为 2026-11-16 增补  
> 适用项目：`E:\<用户名>\AI\Enhanced Gateways`，端口默认 **8797 / 8798 / 8799 / 8796 / 8897**（TTS 本地兜底 Kokoro 用 8880）  
> 与原有的 `E:\<用户名>\AI\gateways`（8787 / 8788 / 8789）是两套独立进程、独立配置、独立密钥，互不影响。  
> 本文是**新建**的增强版使用说明；目录里旧的《三网关API使用示例.md》是原项目端口的文档，保留作历史参考，本文不修改它。

---

## 目录

- [0. 开始之前：端口、启动、认证](#0-开始之前端口启动认证)
- [1. 通用约定：响应头、错误、缓存、停用与「已改路由」](#1-通用约定响应头错误缓存停用与已改路由)
- [2. LLM 文本网关 8797](#2-llm-文本网关-8797)
- [3. 图片网关 8798](#3-图片网关-8798)
- [4. 视频网关 8799](#4-视频网关-8799)
- [5. TTS 语音网关 8796](#5-tts-语音网关-8796)
- [6. 监控面板 8897](#6-监控面板-8897)
- [7. 故障排查与常见坑](#7-故障排查与常见坑)
- [8. 附录](#8-附录)

---

## 0. 开始之前：端口、启动、认证

### 0.1 端口与优先级

| 组件     | 默认端口 | 环境变量（最高优先级）     | 配置文件键         |
| ------ | ---- | --------------- | ------------- |
| LLM 文本 | 8797 | `EG_LLM_PORT`   | `ports.llm`   |
| 图片生成   | 8798 | `EG_IMAGE_PORT` | `ports.image` |
| 视频生成   | 8799 | `EG_VIDEO_PORT` | `ports.video` |
| TTS 语音  | 8796 | `EG_TTS_PORT`   | `ports.tts`   |
| 本地 Kokoro | 8880 | `EG_KOKORO_PORT` | `ports.kokoro` |
| 监控面板   | 8897 | `EG_PANEL_PORT` | `ports.panel` |

唯一配置源：`config/enhanced-config.json`。解析优先级：

```
EG_<组件>_PORT 环境变量  >  ports.<组件>  >  defaults.<组件>  >  内置默认值
```

改端口只需编辑该文件，各组件与所有启动脚本会一起生效：

```json
{
  "ports":    { "llm": 8797, "image": 8798, "video": 8799, "tts": 8796, "panel": 8897 },
  "defaults": { "llm": 8797,  "image": 8798, "video": 8799, "tts": 8796, "panel": 8897 }
}
```

临时覆盖（不落盘）：`set EG_LLM_PORT=19997` 后再启动。`GET /healthz` 会回显当前所有端口。

### 0.2 启动

| 目的               | 脚本                                                                                                          |
| ---------------- | ----------------------------------------------------------------------------------------------------------- |
| 一次启动全部           | `scripts\启动所有网关.bat`                                                                                                |
| 只启动核心四网关（含 TTS） | `scripts\启动核心网关.bat`（拉起 8797/8798/8799/**8796** + 8897 面板，不碰 ComfyUI 与 adapter）                     |
| 单独启动             | `llm\start-llm.bat`、`image\start-image.bat`、`video\start-video.bat`、`tts\start-tts.bat`、`control-panel\start-control-panel.bat` |
| 停止全部 / 只停核心     | `scripts\停止所有网关.bat` / `scripts\停止核心网关.bat`（后者同样会给 `tts` 写 `.stop-gateway` 哨兵并关闭 8796）                  |
| 健康检查（PowerShell） | `tools\check-gateways.ps1`（已覆盖 TTS 8796；`-Restart` 支持 `tts`）                                                 |

启动后验证：

```bash
curl http://127.0.0.1:8797/healthz
curl http://127.0.0.1:8798/healthz
curl http://127.0.0.1:8799/healthz
curl http://127.0.0.1:8796/healthz     # TTS 网关
curl http://127.0.0.1:8897/api/healthz
```

返回里有 `"enhanced": true`、`"core_version": "1.2.0"`、`"ports"`、`"route_audit"`，说明跑的是增强版。

### 0.3 认证

**调用方不需要 API Key**。网关只用集中凭证库 `shared/credentials.json`（`ref:<槽位>`）、
各组配置里的凭证池与 `shared/env.local.bat` 去访问上游。轮换上游 key 在面板「凭证管理」Tab
改一次即可，含 TTS 在内的相关网关会自动重启生效。  
`Authorization` 头可省略；若客户端（如 OpenAI SDK、Claude Code）强制要求填，随便填一个占位串即可。

请求统一为 `Content-Type: application/json`，UTF-8。所有响应均为 JSON（文件下载端点除外）。

---

## 1. 通用约定：响应头、错误、缓存、停用与「已改路由」

### 1.1 增强响应头一览

三个网关的成功与失败响应都会带这些头，客户端可只看头就判断请求实际走了哪条路。

| 响应头                                | 取值                                                                          | 说明                            |
| ---------------------------------- | --------------------------------------------------------------------------- | ----------------------------- |
| `X-Routed-Via-Enhanced`            | `llm` / `image` / `video`                                                   | 标明经过增强管道                      |
| `X-Enhanced-Cache`                 | `MISS` / `HIT`                                                              | 响应缓存状态（LLM、图片；流式与 Fusion 不缓存） |
| `X-Enhanced-Route`                 | `auto` / `as-requested` / `default` / `rerouted` / `unavailable` / `fusion` | 路由结果状态                        |
| `X-Enhanced-Route-Changed`         | `true`                                                                      | **仅「已改路由」时出现**，即客户端要的模型没用上    |
| `X-Enhanced-Route-Status`          | `REROUTED`                                                                  | 同上，纯 ASCII 值，便于日志采集与告警规则      |
| `X-Enhanced-Route-Requested-Model` | 模型 ID                                                                       | 客户端请求（或网关默认）的模型               |
| `X-Enhanced-Route-Resolved-Model`  | 模型 ID                                                                       | 实际完成调用的模型                     |
| `X-Enhanced-Route-Reason`          | 原因码                                                                         | 见 1.2 的原因码表                   |

### 1.2 「已改路由」标注（core 1.2.0 新增）

**触发场景**：客户端指定的模型（或网关配置的默认模型）被停用、不存在、已标记失效，或调用失败后走了 fallback 链，最终由**另一个模型**完成了请求。以前这是静默的，客户端只能从响应体 `model` 字段猜测；现在响应头与响应体字段都会明确写出。

响应体只在「改了路由」或「指定模型不可用」时多出一个顶层字段，**正常响应完全不注入**，不破坏 OpenAI 兼容 schema。下面是 2026-11-13 一次真实响应的片段（长文本已省略）：

```json
{
  "id": "chatcmpl-...",
  "model": "openai-fast",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "..."}, "finish_reason": "stop"}],
  "enhanced_route": {
    "changed": true,
    "label": "已改路由",
    "state": "rerouted",
    "requested_model": "MedAIBase/AntAngelMed",
    "resolved_model": "openai-fast",
    "reason": "model_disabled",
    "reason_label": "指定模型已停用",
    "group": "modelscope",
    "disabled_reason": "巡检判定失效",
    "disabled_at": "2026-11-13T02:10:00Z",
    "specified": true,
    "served_by": "<组名>::openai-fast::<key_id>"
  }
}
```

> 实际由哪个模型完成取决于当时的候选排序、冷却与上游可用性，每次可能不同  
> （实测还出现过 `gpt-oss-20b`）。请以 `enhanced_route.resolved_model` 或  
> `X-Enhanced-Route-Resolved-Model` 为准。

原因码表：

| `reason`                | 含义                                                 | 典型处置                                    |
| ----------------------- | -------------------------------------------------- | --------------------------------------- |
| `model_disabled`        | 成员 `enabled=false`（含 `0` / `"false"` / `"no"` 等写法） | 换模型，或从面板重新启用                            |
| `group_disabled`        | 整个上游组被停用                                           | 同上                                      |
| `unknown_model`         | 配置里没有这个模型 ID                                       | 查 `GET /v1/models`                      |
| `dead_model`            | 被 `dead-models.json` 历史失效名单标记                      | 巡检修复后清名单                                |
| `default_fallback`      | 未指定模型，但配置的 `default_model` 已停用，自动退化到其它候选           | 改配置里的 `default_model`                   |
| `upstream_fallback`     | 指定模型可用，但本次调用失败（429 / 5xx / 冷却），由 fallback 链完成      | 查看 `/status` 冷却与 `/activity`            |
| `requested_unavailable` | 请求模型不可用且实际模型未能上报时的兜底标注                             | 结合 `X-Enhanced-Route-Resolved-Model` 排查 |

状态码 `202`（视频任务受理）同样算「成功换模型」。若请求模型不可用且整条链都失败，返回错误响应时头为 `X-Enhanced-Route: unavailable`，字段 `label` 变成「指定模型不可用」，`changed=false`。

**读取示例**：

```bash
curl -s -D - -o /dev/null -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"MedAIBase/AntAngelMed","messages":[{"role":"user","content":"你好"}],"max_tokens":20}'
```

```python
import json, urllib.request
req = urllib.request.Request(
    "http://127.0.0.1:8797/v1/chat/completions",
    data=json.dumps({"model": "MedAIBase/AntAngelMed",
                     "messages": [{"role": "user", "content": "你好"}]}).encode(),
    headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req) as r:
    changed = r.headers.get("X-Enhanced-Route-Changed") == "true"
    reason = r.headers.get("X-Enhanced-Route-Reason")
    body = json.loads(r.read())
print("已改路由:", changed, "原因:", reason)
print("字段标注:", body.get("enhanced_route"))
print("实际模型:", body.get("model"))
```

**配置开关**（`config/enhanced-config.json`）：

```json
"route_audit": {
  "enabled": true,          // false = 只关标注，不改路由行为
  "annotate_body": true,    // false = 只保留响应头，响应体零额外字段（适合严格 schema 校验的客户端）
  "emit_events": true       // 发布 route.changed / route.unavailable 到事件总线
}
```

**边界说明（有意保留，不改变原有对外契约）**：

1. 标注只做「告知」，**不把静默 fallback 改成 404 或 400**。客户端若不希望被换模型，请自行检查 `X-Enhanced-Route-Changed`。
2. `auto` / 不指定 `model` / `fusion` 是网关自选路或虚拟模型，本身不算「改路由」；只有网关默认模型被替换时才标。
3. 原生 OpenAI 流式（`stream:true`）逐行透传上游 SSE，不改事件流内容，**只在响应头标注**；Anthropic 流式同理。
4. 缓存 TTL（默认 600s）内命中不会重新校验停用状态，缓存条目里的标注在命中时按当前请求重新生成，TTL 到期后自然与最新配置一致。
5. 事件总线事件可在 `GET /admin/enhanced` 的 `recent_route_changes` 或面板「日志事件」Tab 查看。
6. 非 OpenAI 协议（Anthropic / Gemini / Ollama）的响应里 `model` / `modelVersion` 字段保持  
   原有取值（即**请求模型**），这是协议适配层既有行为，未改动；实际完成调用的模型请读  
   `enhanced_route.resolved_model` 或 `X-Enhanced-Route-Resolved-Model`。
7. 缓存命中时，标注与首次完全一致：缓存条目里额外保存了首次的实际服务者，客户端看不到该内部字段。

### 1.3 停用标识与模型列表一致性

组 `enabled` 与成员 `enabled` 都可能被巡检写成停用，并附 `disabled_reason` / `disabled_at`。  
`GET /v1/models`、`GET /api/tags`、`GET /status`、`build_candidates()` 共用 `core.availability` 这一处判断，所以**列出来的就是能调的**，不会再把停用模型暴露成「幽灵模型」。  
`no_auto_enable` 只是「禁止自动恢复」的元数据，不是停用标识。

### 1.4 错误响应与状态码

```json
{"error": {"message": "free-pool exhausted", "code": "free_pool_exhausted",
           "type": "invalid_request_error", "detail": {"attempts": []}}}
```

| 状态        | 含义                                  | 建议                                 |
| --------- | ----------------------------------- | ---------------------------------- |
| 400       | 参数缺失 / JSON 非法 / 指定模型不存在（图片网关是严格校验）；**也包含上游返回的 4xx 参数错误，原样透传上游原文** | 对照参数表；`error.member` 指出是哪个上游拒的 |
| 401 / 403 | 上游鉴权失败（key 无效/无权限），不再是 429 | 查凭证槽位                              |
| 404       | 路径或任务 ID 不存在                        | 查端点清单                              |
| 429       | 免费池耗尽、组级 RPM 限速、每日配额用完              | 看 `detail.attempts` 与 `/status` 冷却 |
| 499       | 客户端中途断开                             | 网关已主动停止空转                          |
| 502 / 503 | 上游全失败 / 无可用凭证 / Fusion 扇出全失败        | 看 `/activity` 与日志                  |
| 504       | 超过 `max_request_sec` 总时限            | 缩短 prompt 或调大配置                    |
| 202（视频）   | 任务已受理，不是错误                          | 用返回的 `id` 轮询                       |

> **4xx 与 5xx 的语义边界（2026-11-22 修正）**：上游 4xx 表示"你的请求有问题"，网关直接回同样状态码 + 上游原文，**不做冷却式故障转移、不伪装成 429**；5xx / 429 / 冷却中才属于"稍后重试"，由 `_retry` 预算内自动重试，预算耗尽回 503 + `retry_after_sec`。500 只代表网关自身 bug（会带 `type: internal_error` 并在日志留完整堆栈）。

---

## 2. LLM 文本网关 8797

### 2.1 端点清单

| 方法   | 路径                                       | 说明                               |
| ---- | ---------------------------------------- | -------------------------------- |
| POST | `/v1/chat/completions`                   | OpenAI 原生对话（含 `stream:true` SSE） |
| POST | `/v1/messages`                           | Anthropic Messages 协议            |
| POST | `/v1beta/models/<model>:generateContent` | Gemini 协议                        |
| POST | `/api/chat`、`/api/generate`              | Ollama 协议                        |
| GET  | `/v1/models`                             | 真实可调用模型列表                        |
| GET  | `/api/tags`                              | Ollama 格式模型列表                    |
| GET  | `/status`                                | 组 / 成员 / 凭证 / 冷却状态               |
| GET  | `/activity`                              | 近期请求活动轨迹                         |
| GET  | `/healthz`                               | 增强健康检查（端口、能力、路由表、事件计数）           |
| GET  | `/admin/routes`                          | 端点注册表                            |
| GET  | `/admin/cache`、`POST /admin/cache`       | 缓存统计 / `{"action":"clear"}` 清空   |
| GET  | `/admin/enhanced`                        | 核心版本、配置、事件、最近改路由记录               |
| GET  | `/admin/sync`、`/admin/health-check`      | 手动模型同步 / 巡检                      |
| POST | `/admin/reset`                           | 重置冷却、配额等                         |

### 2.2 `POST /v1/chat/completions` 参数

| 字段                      | 类型             | 必填 | 说明                                                              |
| ----------------------- | -------------- | -- | --------------------------------------------------------------- |
| `messages`              | array          | 是  | `[{"role":"system"/"user"/"assistant","content":"..."}]`，不可为空   |
| `model`                 | string         | 否  | 省略或 `auto` 由网关按能力序选；填具体 ID 精确优先；`fusion` / `fusion:fast` 走多模型融合 |
| `stream`                | bool           | 否  | `true` 返回 `text/event-stream` 逐块输出                              |
| `max_tokens`            | int            | 否  | 最大输出 token。推理模型给太小可能只输出思维链，网关会回退到 `reasoning_content`           |
| `temperature`           | float          | 否  | 0~2，默认上游值                                                       |
| `top_p`                 | float          | 否  | 核采样                                                             |
| `stop`                  | string / array | 否  | 停止词                                                             |
| `n`                     | int            | 否  | 返回条数（多数免费上游只支持 1）                                               |
| `tools` / `tool_choice` | array / object | 否  | OpenAI function calling schema，仅 `tools=true` 的成员适合             |
| `response_format`       | object         | 否  | 如 `{"type":"json_object"}`，取决于上游                                |
| `_eg_protocol`          | string         | 内部 | 协议适配内部标记，客户端不要传                                                 |

### 2.3 curl 示例

**基础对话**

```bash
curl -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","max_tokens":120,
       "messages":[{"role":"system","content":"你是简洁的助手"},
                   {"role":"user","content":"用一句话说明月亮为什么会发光"}]}'
```

**流式**

```bash
curl -N -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":true,"messages":[{"role":"user","content":"写一首五言绝句"}]}'
```

每行 `data: {...}`，末块 `finish_reason:"stop"`。流式响应头同样带 `X-Enhanced-Route*`。

**指定被停用的模型，观察「已改路由」**

```bash
curl -s -D - -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"MedAIBase/AntAngelMed","max_tokens":30,
       "messages":[{"role":"user","content":"你好"}]}'
```

关注 `X-Enhanced-Route: rerouted`、`X-Enhanced-Route-Changed: true`、响应体 `enhanced_route`。

**Fusion 多模型融合**

```bash
curl -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"fusion","max_tokens":200,
       "messages":[{"role":"user","content":"比较栈和队列，各给一个使用场景"}]}'
```

响应 `enhanced` 字段给出参与模型与 judge：`{"fusion":true,"models":[...],"count":3,"judge":"..."}`。

### 2.4 Python 示例

```python
# 标准库写法（零依赖）
import json, urllib.request

def chat(messages, model="auto", **kw):
    payload = {"model": model, "messages": messages, **kw}
    req = urllib.request.Request(
        "http://127.0.0.1:8797/v1/chat/completions",
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=180) as r:
        return r.headers, json.loads(r.read())

h, body = chat([{"role": "user", "content": "你好"}], max_tokens=50)
print(body["choices"][0]["message"]["content"])
print("已改路由:", h.get("X-Enhanced-Route-Changed"))
```


```python
# OpenAI SDK 直连（api_key 为占位）
from openai import OpenAI
client = OpenAI(base_url="http://127.0.0.1:8797/v1", api_key="enhanced")
r = client.chat.completions.create(
    model="auto",
    messages=[{"role": "user", "content": "讲个冷笑话"}],
    max_tokens=80)
print(r.choices[0].message.content)
```

### 2.5 四种客户端协议

**Anthropic**（Claude Code 可把 `ANTHROPIC_BASE_URL` 指向 8797）

```bash
curl -X POST http://127.0.0.1:8797/v1/messages \
  -H "Content-Type: application/json" -H "x-api-key: placeholder" \
  -d '{"model":"auto","max_tokens":80,
       "messages":[{"role":"user","content":"列出三个设计模式"}]}'
```

**Gemini**

```bash
curl -X POST "http://127.0.0.1:8797/v1beta/models/auto:generateContent" \
  -H "Content-Type: application/json" \
  -d '{"contents":[{"role":"user","parts":[{"text":"一句话介绍观察者模式"}]}],
       "generationConfig":{"maxOutputTokens":80}}'
```

**Ollama**

```bash
curl -X POST http://127.0.0.1:8797/api/chat \
  -H "Content-Type: application/json" \
  -d '{"model":"auto","stream":false,"messages":[{"role":"user","content":"你好"}]}'

curl http://127.0.0.1:8797/api/tags
```

协议适配由 `core/protocols.py` 完成：入站转 OpenAI、出站转回客户端格式；响应头标注在所有协议上都保留，`enhanced_route` 字段在协议转换之后注入，不会被转换覆盖。

### 2.6 响应结构

```json
{
  "id": "chatcmpl-...",
  "object": "chat.completion",
  "created": 1763000000,
  "model": "agnes-2.5-flash",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "..."},
               "finish_reason": "stop"}],
  "usage": {"prompt_tokens": 18, "completion_tokens": 42, "total_tokens": 60}
}
```

出现「已改路由」时额外多 `enhanced_route`；出现 Fusion 时额外多 `enhanced`。

---

## 3. 图片网关 8798

### 3.1 端点清单

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/images/generations`、`/images/generations` | 文生图 / 图生图 |
| GET | `/v1/models` | 可调用图片模型（含 `sizes`） |
| GET | `/status` | 组、凭证、冷却、默认模型 |
| GET | `/activity` | 图片任务活动轨迹 |
| GET | `/healthz` | 增强健康检查 |
| GET | `/files/<文件名>` | 取回落盘图片 |
| GET | `/admin/cache`、`POST /admin/cache` | 缓存统计 / 清空 |
| GET | `/admin/routes`、`/admin/enhanced` | 注册表 / 增强信息 |

### 3.2 参数

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `prompt` | string | 是 | 画面描述，英文通常更稳 |
| `model` | string | 否 | 缺省用配置 `default_model`（当前 `agnes-image-2.5-flash`）。**显式指定时严格校验**，模型不存在或已停用直接 400，不会换模型 |
| `size` | string | 否 | 如 `1024x1024`，或模型支持档位；缺省取配置 `default_size` |
| `n` | int | 否 | 生成张数，1~8，缺省 1 |
| `response_format` | string | 否 | 仅对 `supports_response_format=true` 的成员透传 |
| `image` / `image_url` | string / array | 图生图时 | 单图传字符串，多图传数组（仅 Agnes 组支持多参考图）。支持 http(s) URL、本地绝对路径、裸 base64、`data:` URI、OpenAI `{"url": ...}` 字典 |
| `strength` | float | 否 | 图生图重绘强度 0~1，缺省 0.75。**只在同时带 `image`/`image_url` 时才发给上游**；纯文生图带了也会被网关丢弃（否则 agnes 文生图队列会 400 `strength is not supported by text image queue`） |
| `seed` | int | 否 | 固定种子复现 |
| `ref_image_compress` | bool | 否 | 缺省 `true`。**发给上游前把超标的参考图压到 `max_kb`（默认 700KB）内**，只压超标的，未超标原样透传；传 `false` 可关闭（排障/对比画质用） |
| `negative_prompt` / `style` / `prompt_extend` / `watermark` | mixed | 否 | **智能路由**：支持负向的源（如 pollinations flux 的 `?negative=` 参数）原样透传；不支持的源（如 agnes text image queue 收到 `negative_prompt` 会 400）会自动把 negative 内容拼入正向 prompt 尾部（`"; blurry"` 形式）。成员/组可通过 `supports_negative_prompt: false` 显式标注走拼接路径，缺省默认透传。 |

> 携带参考图时，网关只挑配置 `img2img: true` 的上游，绝不静默降级成纯文生图。

### 3.3 curl 示例

**文生图**

```bash
curl -X POST http://127.0.0.1:8798/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{"prompt":"a lone lighthouse under a starry sky, cinematic lighting",
       "model":"agnes-image-2.5-flash","size":"1024x1024","n":1,"seed":42}'
```

**图生图（单参考图）**

```bash
curl -X POST http://127.0.0.1:8798/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{"prompt":"same composition, watercolor style","model":"agnes-image-2.5-flash",
       "image":"E:/<用户名>/Pictures/ref.png","strength":0.6}'
```

**指定停用组的模型（严格 400 + 标注）**

```bash
curl -s -D - -X POST http://127.0.0.1:8798/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{"prompt":"a cat","model":"cogview-3-flash"}'
```

`cogview-3-flash` 所在 `zhipu-image` 组已停用，返回 400，头为 `X-Enhanced-Route: unavailable`，体里 `enhanced_route.label` 为「指定模型不可用」。

### 3.4 Python 示例

```python
import json, urllib.request

def generate(prompt, **kw):
    req = urllib.request.Request(
        "http://127.0.0.1:8798/v1/images/generations",
        data=json.dumps({"prompt": prompt, **kw}, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=240) as r:
        return r.headers, json.loads(r.read())

h, body = generate("a red fox in snow", n=1, size="1024x1024")
print(body["data"][0]["url"])                  # 本地 /files/ 链接
print(body["saved"][0]["local_path"])          # 落盘绝对路径
print(body["_gateway"]["model"])               # 实际使用的模型
print(body.get("enhanced_route"))              # 若默认模型被换则有值
```

### 3.5 响应结构

```json
{
  "created": 1763000000,
  "data": [{"url": "http://127.0.0.1:8798/files/agnes-20261113-xxxx.png"}],
  "saved": [{"ok": true, "url": "", "local_path": "E:\\...\\outputs\\images\\xxx.png",
             "file": "xxx.png", "local_url": "http://127.0.0.1:8798/files/xxx.png",
             "error": ""}],
  "_gateway": {"via": "agnes-image::agnes-image-2.5-flash::k1",
               "group": "agnes-image", "model": "agnes-image-2.5-flash",
               "cost_sec": 3.2, "attempts": []}
}
```

`data` 是 OpenAI 兼容部分，`saved` 是网关附加的落盘信息，`_gateway` 是实际路由与尝试记录。改路由时额外多 `enhanced_route`。

---

## 4. 视频网关 8799

### 4.1 端点清单

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/videos`、`/videos` | 提交视频任务（202 异步） |
| GET | `/v1/videos/<id>?wait=N` | 查询 / 阻塞等待任务 |
| GET | `/v1/videos` | 全部任务列表 |
| POST | `/v1/videos/long` | 长视频分段编排 |
| GET | `/v1/videos/long?job_id=<id>` | 查长视频任务进度与成片 |
| GET | `/v1/models` | 可调用视频模型（时长、分辨率、比例支持） |
| GET | `/status` | 组、凭证、冷却 |
| GET | `/activity` | 视频任务活动轨迹 |
| GET | `/healthz` | 增强健康检查 |
| GET | `/files/<文件名>` | 下载生成的 mp4 |
| GET | `/longvideo/<文件名>` | 下载长视频成片 |
| GET | `/admin/routes`、`/admin/enhanced` | 注册表 / 增强信息 |

### 4.2 参数（`POST /v1/videos`）

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `prompt` | string | 是 | 视频内容描述，中文可用 |
| `model` | string | 否 | 缺省取 `default_model`。**显式指定时先严格核对**：模型不存在/已停用/无凭证直接 400（`message` 带当前可用模型），不再静默换；存在时**一定排在候选首位**（不打乱），失败后才可能 fallback 并带 `X-Enhanced-Route-Changed` 标注。当前可用：`agnes-video-2.5-flash`、`cogvideox-flash` |
| `strict_model` | bool | 否 | `true` = 只走 `model` 指定的那一个，失败直接返回真实原因（冷却/队列满/限流），绝不 fallback。也可在 `video-config.json` 顶层配全局默认 |
| `seconds` / `duration` | int / string | 否 | 4~12 秒，超出自动夹到边界，缺省 5 |
| `size` / `resolution` | string | 否 | `720P` / `1080P` / `1K` / `2K`，或 `1280x720` 这类像素尺寸（会换算成 `aspect_ratio`） |
| `aspect_ratio` | string | 否 | `16:9` / `9:16` / `1:1` |
| `mode` | string | 否 | `text`（缺省）/ `reference`（多图参考）/ `keyframe`（单图或首尾帧）；不填时按传入字段自动推断 |
| `image` / `image_url` | string | 单图 | 参考图，base64 / URL / 本地路径 |
| `first_frame` / `last_frame` | string | 首尾帧 | 同上三种格式。**base64 / data URI 超过 `max_kb`（默认 700KB）时会先压缩再发给上游**，URL 与本地路径不动 |
| `reference_images` | array | 多图 | 角色 / 画风一致性锚图 |
| `reference_videos` / `style_prefix` | array / string | 否 | 一致性三件套，由 `video_consistency` 注入 |
| `negative_prompt` / `seed` / `prompt_extend` / `watermark` / `audio` | mixed | 否 | **智能路由**：支持负向的上游（如 zhipu-video、local-comfyui-wan，已标注 `supports_negative_prompt: true`）原样透传；不支持的上游（默认行为）会把 negative 拼入正向 prompt 末尾避免 400。成员/组可通过 `supports_negative_prompt: false/true` 显式控制，缺省透传。 |
| `wait` | int | 否 | 请求体或 query 里传，同步阻塞等待最多 N 秒（上限 900），返回 200 + 任务对象。**同时是网关内部重试的总时限**：队满原地重试 + 预算重试合计不超过 N 秒，到点立刻回真实 503 + `retry_after_sec` |

> 模式互斥由网关自动清理：`reference` 会剥掉单图 / 首尾帧字段，`keyframe` 会剥掉多图字段，`text` 剥掉全部图像字段，避免上游 400。

### 4.3 curl 示例

**异步提交 + 轮询**

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{"prompt":"古风少女持伞走过石桥，镜头缓慢横移",
       "model":"agnes-video-2.5-flash","seconds":6,"size":"720P","aspect_ratio":"16:9"}'
# -> 202 {"id":"vt_...","status":"queued","model":"agnes-video-2.5-flash", ...}

curl "http://127.0.0.1:8799/v1/videos/vt_xxxx?wait=120"
```

**一次同步等待**

```bash
curl -X POST "http://127.0.0.1:8799/v1/videos?wait=300" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"一只猫在阳光下打盹","seconds":5}'
```

**图生视频 / 首尾帧**

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{"prompt":"镜头缓缓推进","mode":"keyframe",
       "first_frame":"http://127.0.0.1:8798/files/frame_a.png",
       "last_frame":"E:/<用户名>/Pictures/frame_b.png","seconds":5}'
```

**长视频编排**

```bash
curl -X POST http://127.0.0.1:8799/v1/videos/long \
  -H "Content-Type: application/json" \
  -d '{"prompt":"古风少女持伞走过石桥","target_seconds":10,
       "segment_seconds":5,"model":"agnes-video-2.5-flash","crossfade":0}'
# -> {"job_id":"vl_...","status":"queued","segments":2}

curl "http://127.0.0.1:8799/v1/videos/long?job_id=vl_xxxx"
```

> 每一段都是一次真实生成，提交即可能产生费用，先用 2 段最短验证。

### 4.4 Python 示例

```python
import json, time, urllib.request, urllib.parse

BASE = "http://127.0.0.1:8799"

def post(path, payload):
    req = urllib.request.Request(
        BASE + path,
        data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=300) as r:
        return r.headers, json.loads(r.read())

h, task = post("/v1/videos", {"prompt": "海浪拍打礁石，慢镜头", "seconds": 5})
tid = task["id"]
print("已改路由:", h.get("X-Enhanced-Route-Changed"),
      "实际模型:", task.get("model"),
      "标注:", task.get("enhanced_route"))

while True:
    with urllib.request.urlopen(BASE + "/v1/videos/" + urllib.parse.quote(tid) + "?wait=30") as r:
        t = json.loads(r.read())
    print(t["status"], t.get("progress"))
    if t["status"] in ("completed", "failed"):
        print(t.get("local_url") or t.get("error"))
        break
    time.sleep(2)
```

### 4.5 任务对象与状态机

```
queued -> processing -> completed -> (落盘 local_path / local_url / file)
                     \-> failed   -> error
```

| 字段 | 说明 |
|---|---|
| `id` | `vt_` 开头的任务 ID |
| `status` | `queued` / `processing` / `completed` / `failed` |
| `model` / `group` | 实际使用的模型与上游组 |
| `progress` | 0~100 |
| `url` | 上游原始视频地址 |
| `local_path` / `file` / `local_url` | 落盘绝对路径、文件名、`/files/` 访问链接 |
| `error` | 失败原因 |
| `created_at` / `updated_at` / `completed_at` | Unix 秒 |
| `enhanced_route` | 提交时若发生改路由，后续查询任务会持续带上该字段 |

提交响应（202）是完整任务对象，查询响应是精简后的 `public_task`；两者都带 `X-Enhanced-Route*` 头。

---

## 5. TTS 语音网关 8796

独立于文本/图片/视频网关的语音合成服务，OpenAI `/v1/audio/speech` 兼容；
上游按 `sources` 有序引擎链尝试，远端失败自动落到本地免费源（edge-tts / Kokoro）。
与其余三网关共用 `core.router` 与 `shared/gw_core` 安全层，但**不挂缓存/Fusion 管道**。

### 5.1 端点清单

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/audio/speech` | 合成：JSON 入参 → 音频字节流（非 JSON） |
| GET | `/v1/audio/speech` | 合成前探测：返回 200 JSON（`finalize.py --tts gateway` 走此端点），**不是**合成 |
| GET | `/healthz` / `/health` | 健康检查，含 `engines` 与默认音色 |
| GET | `/status` | `engine_chain`（实际生效链）、`sources`（每源状态与凭证来源）、默认音色/格式 |
| GET | `/v1/models` | 通用入口 `tts-1` + 每个配置源的真实模型 ID（带 `state` / `chain_index`） |
| GET | `/activity` | 活动记录 |
| GET | `/admin/routes` | 端点注册表 |

### 5.2 `POST /v1/audio/speech` 参数

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `input` | string | 是 | 待合成文本；空串返回 400 |
| `voice` | string | 否 | 音色名，默认 `zh-CN-XiaoxiaoNeural`；edge-tts 支持其系统音色，远端引擎可能忽略 |
| `model` | string | 否 | 不填走引擎链自动选择；远端源会用 `model_override` / `default_model` 覆盖 |
| `response_format` | string | 否 | `mp3`（默认）/ `wav` / `opus` / `aac` / `flac` / `ogg` / `pcm` / `m4a`；非 mp3 由本地 ffmpeg 转码 |

成功返回 `200` + 二进制音频、`Content-Type: audio/<fmt>`（mp3 为 `audio/mpeg`）；
全部引擎失败返回 `502` + `{"error":{"message":"TTS 合成失败: ..."}}`。
**注意响应体不是 JSON**，不要用 `response.json()` 解析。

### 5.3 curl 示例（Git Bash）

```bash
# 合成到文件（默认音色 / mp3）
curl -sS -X POST http://127.0.0.1:8796/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"input":"你好，这是语音合成测试。","voice":"zh-CN-XiaoxiaoNeural"}' \
  -o out.mp3

# 指定模型 + wav
curl -sS -X POST http://127.0.0.1:8796/v1/audio/speech \
  -H 'Content-Type: application/json' \
  -d '{"input":"Hello.","model":"higgs-tts-v3","response_format":"wav"}' \
  -o out.wav

# 合成前探测（finalize.py 走的就是这个）
curl -sS http://127.0.0.1:8796/v1/audio/speech
# -> {"ok":true,"service":"enhanced-tts-gateway",
#     "engines":["bosonai","edge-tts","kokoro"],"default_voice":"zh-CN-XiaoxiaoNeural"}

# 看引擎链与各源凭证状态
curl -sS http://127.0.0.1:8796/status
```

### 5.4 Python 示例（标准库，零依赖）

```python
import json, urllib.request

body = {"input": "你好，这是语音合成测试。",
        "voice": "zh-CN-XiaoxiaoNeural",
        "response_format": "mp3"}
req = urllib.request.Request(
    "http://127.0.0.1:8796/v1/audio/speech",
    data=json.dumps(body).encode("utf-8"),
    headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=60) as r:
    audio = r.read()          # 音频字节，不是 JSON
open("out.mp3", "wb").write(audio)
print("bytes:", len(audio))
```

OpenAI SDK 也可直连：`OpenAI(base_url="http://127.0.0.1:8796/v1", api_key="x")`，
再 `client.audio.speech.create(model="tts-1", voice="alloy", input="...")`，把返回的字节写文件。
SDK 传的 `voice` 会透传给引擎；若音色名对该引擎无效，该段失败后自动落到下一段
（`edge-tts` 只对 `default` / `none` / 空串做默认音色回退）。

### 5.5 引擎链与凭证

| 源 | 类型 | 位置 / 模型 | 密钥 |
|---|---|---|---|
| `bosonai` | openai | `https://api.boson.ai/v1`，`higgs-tts-v3` | `ref:boson#0`（集中凭证库） |
| `unrealspeech` | unrealspeech | 上游 `English_USA_Female_1` | 无 key，`enabled:false` 未进链 |
| `edge-tts` | edge-tts | 本地（微软在线音色，免费） | 免密钥 |
| `kokoro` | openai | `http://127.0.0.1:8880/v1` 本地 Kokoro | 免密钥 |

链路优先级可用面板「模型管理 → TTS」的 `move_group` 调整；每源 `api_key` 支持
`ref:<槽位>` / `ENC[...]` / `env:XXX`，详见 [0.3 认证](#03-认证) 与第 6 节「凭证管理」。
`GET /v1/models` 里每源带 `state`：`active`（已生效）/ `no_key`（待密钥）/ `disabled`（已停用），
`chain_index` 表示在链中的位置。

---

## 6. 监控面板 8897

页面 `http://127.0.0.1:8897/`，左侧 8 个 Tab：
总览 / LLM 文本 / 图片生成 / 视频生成 / TTS 语音 / 模型管理 / 凭证管理 / 日志事件。
「日志事件」里可以看到 `route.changed`、`route.unavailable` 事件，用于统计静默换模型的频率。
「凭证管理」直接读写 `shared/credentials.json`：列出每槽位被哪些网关引用、轮换 key（自动重启引用它的网关，含 TTS）、显示明文、删除未引用槽位。

| 方法 | 路径 | 说明 |
|---|---|---|
| GET | `/api/overview` | 汇总配额、健康、增强能力 |
| GET | `/api/config` | 统一配置与端口 |
| GET | `/api/gateway?gw=llm` | 单个网关详情 |
| GET | `/api/events` | 事件总线聚合流 |
| GET | `/api/routes` | 各组件端点注册表 |
| GET | `/api/log?gw=llm` | 运行日志 |
| GET | `/api/healthz` | 面板自身健康 |
| POST | `/api/start`、`/api/stop`、`/api/restart`、`/api/startall`、`/api/stopall` | 启停控制 |
| POST | `/api/manage` | 模型 / 组的启用停用、缩写、增删、凭证等管理动作（body 需带 `gw`） |

`GET /api/manage?gw=tts` 与其它网关返回**同构**的 `groups[].members[] / credentials[]`，
由 `tts_manage_view()` 把 `sources`（引擎链）映射过来，另附 `tts_state` / `tts_order` /
`tts_chain_index` / `tts_reason` 等扩展字段。`gw=tts` 支持全部 11 个 action：
`add_group`、`add_model`（目标源不存在时智能新建）、`remove_model`、`toggle_model`、
`update_model`、`toggle_group`、`remove_group`、`move_group`（TTS 特有，调整链路优先级）、
`reveal_credential`、`remove_credential`、`upsert_credential`。每次保存自动重启 TTS 网关生效。
TTS 的密钥支持三种来源：`ref:<槽位>`（集中凭证库，推荐，与「凭证管理」Tab 联动，如 BosonAI 用
`ref:boson#0`）、`env:变量名`、明文（由面板写入 `shared/env.local.bat`，不落 `tts-config.json`）。
集中槽位改动后，`_restart_cred_consumers()` 会连同 TTS 一起重启生效。

---

## 7. 故障排查与常见坑

| 现象 | 检查顺序 |
|---|---|
| 连接被拒 | 先 `GET /healthz`；确认端口是否被 `EG_*_PORT` 覆盖；`check-gateways.ps1` |
| 返回里没有 `enhanced: true` | 连到原项目 8787 了，或启动的是旧脚本 |
| 请求某个模型却由别的模型回答 | 看 `X-Enhanced-Route-Changed` 与 `enhanced_route.reason`，再查 `GET /v1/models` 是否有该模型 |
| 429 `free_pool_exhausted` | `GET /status` 看冷却、`detail.attempts` 看每个成员失败原因；等 `Retry-After` 或从面板重置冷却 |
| 图片 400「指定的模型不存在或不支持」 | 图片网关显式 `model` 是严格校验；改用 `GET /v1/models` 里的 ID |
| 图生图 400「没有支持 img2img 的上游」 | 当前可用组都没开 `img2img`，先换用 Agnes 图片组 |
| 视频一直 `queued` | 后台轮询线程在跑，用 `?wait=N` 阻塞等待；看 `/activity` 与日志 |
| 推理模型返回空内容 | `max_tokens` 太小，额度全花在思维链；网关已兜底到 `reasoning_content`，可调大 token |
| Fusion 只回来 1 个模型 | 候选池过滤了停用 / 冷却 / 无凭证成员，属正常降级；看 `/admin/enhanced` 的 `fusion.start` 事件 |
| 缓存命中但模型状态已变 | TTL 600s 内不重校验；`POST /admin/cache {"action":"clear"}` 立即失效 |
| Windows 下 curl 引号问题 | 用 Git Bash 跑本文单引号示例；PowerShell 用 `-Body` 变量或直接跑 `.bat` 脚本 |
| TTS 502「所有引擎均不可用」 | 看 `GET /status` 的 `sources[].state`：`no_key` 表示远端凭证未绑定（去面板「凭证管理」绑定槽位）；本地链尾失效则检查 edge-tts 是否安装、Kokoro 8880 是否启动 |
| TTS 合成 `404` | 用了不带 `/v1` 前缀的旧地址；正确是 `http://127.0.0.1:8796/v1/audio/speech`，`GET` 同路径是 probe 不是合成 |
| TTS 音色不对 / 变成英文 | 远端引擎可能忽略中文音色名；显式传 `voice=zh-CN-XiaoxiaoNeural`，或调整引擎链让 `edge-tts` 优先 |

---

## 8. 附录

### 8.1 配置文件速查

| 文件 | 作用 |
|---|---|
| `config/enhanced-config.json` | 端口、缓存、Fusion、协议开关、路由审计开关（唯一配置源） |
| `llm/gateway-config.json` | LLM 组 / 成员 / 凭证 / 冷却 / 巡检 |
| `image/image-config.json` | 图片组 / 成员 / 默认模型 / 尺寸 / 输出目录 |
| `video/video-config.json` | 视频组 / 成员 / 默认时长 / 分辨率 / 轮询间隔 |
| `tts/tts-config.json` | TTS 引擎链（`sources`）/ 音色 / 凭证引用（`api_key: ref:<槽位>`） |
| `shared/credentials.json` | 集中凭证库：所有上游 key 的 DPAPI 密文槽位（`ref:` 引用来源） |
| `shared/env.local.bat` | 少数仍走环境变量的密钥（增强版独立副本，不与原项目共用） |
| `llm/dead-models.json` | 历史失效模型名单，参与 `dead_model` 原因判定 |
| `enh_state/cache_*.json` | 响应缓存落盘 |

### 8.2 自检与验收脚本

```bash
python enh_state/_route_audit_selftest.py        # 21 项纯函数自检，不启动服务、不调上游
python enh_state/_eg_route_verify.py             # 16 项快速 HTTP 验收，不产生真实生成
python enh_state/_eg_route_verify.py --full      # 30 项完整验收（含 2~3 次真实 LLM 对话）
python core/port_cli.py                          # 输出 set "EG_LLM_PORT=..." 供 bat 读取
```

`--full` 只发很短的文本对话请求，**不提交任何图片 / 视频生成任务**，避免产生不可逆的生成费用。

### 8.3 实测结论（2026-11-13 四组件 + 11-16 TTS 补充，core 1.2.0）

| 场景 | 实测 |
|---|---|
| LLM 请求停用成员 `MedAIBase/AntAngelMed` | 200，`REROUTED`，`reason=model_disabled`，实际 `openai-fast` |
| 缓存 HIT / Anthropic 协议 | 标注保留，字段与响应头一致 |
| 正常 `model=auto` | 不标 changed，不注入字段 |
| 图片停用组模型 | 400 + `unavailable` + `group_disabled` |
| 视频默认模型停用 | 字段 `default_fallback`，未误标 changed |
| 模型列表 | LLM 226 / 图片 5 / 视频 1，均不含停用项 |
| 原项目 8788 / 8789 | 仍在运行，未受影响 |
| TTS 8796（11-16 增补） | probe / healthz / status / models 均 200；真实合成 MP3 成功；`finalize.py --tts gateway` 跑通 |
| TTS 引擎链（11-16 增补） | `bosonai → edge-tts → kokoro`；`ref:boson#0` 可解密；断网时本地源兜底 |

### 8.4 与既有文档的关系

| 文档 | 定位 |
|---|---|
| **本文** | 增强版四网关（LLM/图片/视频/TTS）的调用示例、参数、响应头与「已改路由」标注 |
| `README.md` | 项目总览、端口配置、增强能力、停用治理与验收结论 |
| `架构说明.md` | 分层与设计模式（Registry / Strategy / Adapter / Observer 等） |
| `三网关API使用示例.md` | 原项目 8787/8788/8789 的历史示例，端口不同，仅供对照 |
| `使用说明-图片与视频网关.md` | 图片 / 视频上游适配与图生图分区等进阶专题 |
