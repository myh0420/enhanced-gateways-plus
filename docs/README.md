# Enhanced Gateways

在原有 `E:\<用户名>\AI\gateways\` 基础上**完整复制重写**的增强版网关项目。
原项目**一行未改**，两套可同时在线、互不干扰。

> 借鉴 FreeLLMAPI 的多协议适配、响应缓存、多模型融合，并对 LLM / 图片 / 视频 / TTS / 监控面板
> 全部做了架构分层重构。纯 Python 标准库，零第三方依赖，双击 bat 可用。

---

## 一、与原项目的关系

| | 原项目 | Enhanced Gateways |
|---|---|---|
| 路径 | `E:\<用户名>\AI\gateways\` | `E:\<用户名>\AI\Enhanced Gateways\` |
| LLM | 8797 | **8797** |
| 图片 | 8798 | **8798** |
| 视频 | 8799 | **8799** |
| TTS | —（原项目无） | **8796（新增）** |
| 面板 | 8897 | **8897** |
| 代码 | 保持原样 | 复制后重构 + 增强 |
| 密钥 | `shared\env.local.bat` | 自带独立一份同名文件 |

原网关的自动同步、配额冷却、凭证池、死模型治理、异步视频任务等**业务内核保持不变**；
改动集中在「分层骨架 + 增量能力」。

---

## 二、端口可配置化（重点）

**唯一配置源**：`config/enhanced-config.json`

```json
{
  "ports":   {"llm": 8797, "image": 8798, "video": 8799, "tts": 8796, "panel": 8897},
  "defaults":{"llm": 8797, "image": 8798, "video": 8799, "tts": 8796, "panel": 8897},
  "cache":   {"enabled": true, "ttl_sec": 600, "max_entries": 500,
              "components": ["llm", "image"]},
  "fusion":  {"enabled": true, "size": 3, "judge_model": "auto",
              "timeout_sec": 90, "names": ["fusion", "fusion:fast"]},
  "protocols": {"anthropic": true, "gemini": true, "ollama": true}
}
```

优先级（从高到低）：
1. 环境变量 `EG_LLM_PORT` / `EG_IMAGE_PORT` / `EG_VIDEO_PORT` / `EG_TTS_PORT` / `EG_PANEL_PORT`
2. `config/enhanced-config.json` 的 `ports.<组件>`
3. 同文件的 `defaults.<组件>`
4. 内置默认 8797 / 8798 / 8799 / 8796 / 8897

**改一处，全局生效**：Python 服务端、五个 `start-*.bat`、`scripts\` 启停脚本、
`tools\watch_gateways.py`、`tools\check-gateways.ps1`、桌面监控启动器，全部通过
`core/port_cli.py` 读同一份配置。

```bat
python core\port_cli.py all            :: llm=8797 image=8798 video=8799 tts=8796 panel=8897
python core\port_cli.py llm            :: 8797
python core\port_cli.py all --env      :: 输出可直接 call 的 set EG_*_PORT=... 片段
```

> 修改端口后需重启对应组件（配置在进程启动时读取）。

---

## 三、启动

```bat
:: 一键脚本在 scripts\ 目录，下列路径相对项目根
:: 全部启动（推荐，含本地 ComfyUI 与两个 adapter）
双击  scripts\启动所有网关.bat

:: 只启动核心四网关 + 面板（不碰 8188/8198/8199）
双击  scripts\启动核心网关.bat                :: 8797 / 8798 / 8799 / 8796 (+ 8880 本地 Kokoro) + 8897 面板

:: 单独启动
llm\start-llm.bat                     :: 8797
image\start-image.bat                 :: 8798
video\start-video.bat                 :: 8799
tts\start-tts.bat                     :: 8796（BosonAI → edge-tts → 本地 Kokoro 兜底）
tts\start-kokoro.bat                  :: 8880（本地 Kokoro-82M v1.1-zh，已安装；全套/核心启动会自动拉起）
control-panel\start-control-panel.bat :: 8897（自动开浏览器）

:: 全部停止 / 只停核心
双击  scripts\停止所有网关.bat
双击  scripts\停止核心网关.bat                :: 含 8796 / 8880，并给 tts 与 kokoro-local 写 .stop-gateway 哨兵
```

> 本地 Kokoro：模型与独立 venv 在 `E:\<用户名>\AI\kokoro-local\`（127MB 中文量化 ONNX + 52MB 音色包，
> 103 音色），基于 `kokoro-onnx`，Apache 2.0、永久免费可商用、完全离线、无需 key。
> 排在 TTS 引擎链最后，仅在远端与 edge-tts 都失败（如断网）时启用。详见 `使用说明-TTS语音网关.md`。

健康检查（注意 `--noproxy`，本机代理会让本地请求误报 502）：
```bat
curl --noproxy * http://127.0.0.1:8797/healthz
curl --noproxy * http://127.0.0.1:8796/healthz
curl --noproxy * http://127.0.0.1:8880/healthz
curl --noproxy * http://127.0.0.1:8897/api/healthz
```

---

## 四、三项增强的用法

### 1) 多协议适配（LLM 8797）
同一份免费模型池，可直接接四种客户端：

| 协议 | 端点 | 典型客户端 |
|---|---|---|
| OpenAI | `/v1/chat/completions` | WorkBuddy / Cursor / 任意 OpenAI SDK |
| Anthropic | `/v1/messages` | Claude Code / Claude Code CLI |
| Gemini | `/v1beta/models/<model>:generateContent` | Gemini CLI / 原生 SDK |
| Ollama | `/api/chat`、`/api/generate`、`/api/tags` | Ollama 客户端 |

Claude Code 配置示例：
```json
{"ANTHROPIC_BASE_URL": "http://127.0.0.1:8797",
 "ANTHROPIC_API_KEY":  "任意占位"}
```

### 2) 响应缓存（LLM + 图片）
自动按 `model + prompt + 关键参数` 哈希缓存成功响应，TTL 600s，落盘
`enh_state/cache_<组件>.json`，重启后仍可复用。

- 命中时响应头 `X-Enhanced-Cache: HIT`，未命中 `MISS`
- 流式请求、Fusion、非 OpenAI 协议响应不入缓存
- 管理：`GET /admin/cache` 查统计，`POST /admin/cache {"action":"clear"}` 清空

### 3) Fusion 多模型融合（LLM）
把 `model` 填成 `fusion`（3 模型）或 `fusion:fast`（2 模型）：
```json
POST http://127.0.0.1:8797/v1/chat/completions
{"model":"fusion","max_tokens":100,
 "messages":[{"role":"user","content":"一句话说明月亮为何发光"}]}
```
响应里 `enhanced` 字段给出实际参与的模型与 judge：
```json
"enhanced": {"fusion": true,
             "models": ["agnes-2.5-flash","MiMo-V2.6-Flash","google/gemma-4-31b-it"],
             "count": 3, "judge": "agnes-2.5-flash"}
```
候选来自网关自己的活跃成员（已过滤冷却/无凭证），扇出超时不阻塞，
推理模型 `content` 为空时自动回退到 `reasoning_content`。

---

## 五、监控面板（8897）

从「所有内容挤一屏」重构为**左侧导航 8 个 Tab**：

| Tab | 内容 |
|---|---|
| 总览 | 每日配额进度、四网关健康状态条、增强能力概览 |
| LLM / 图片 / 视频 / TTS | 各自独立子页：启停卡片、增强能力、进行中任务、历史记录、运行日志；TTS 页另有引擎链视图 |
| 模型管理 | 加模型 / 加组 / 改缩写 / 停用启用 / 密钥管理，按网关下拉切换（四个网关功能一致）；TTS 另支持「↑ 上移 / ↓ 下移」调整引擎链优先级 |
| 凭证管理 | 集中管理所有网关 API Key（存于 `shared/credentials.json`，DPAPI 加密）。改一次 → 所有引用该槽位的网关自动生效并重启；显示指纹便于识别同 key 的多处引用；被引用槽位禁止删除 |
| 日志 / 事件 | 网关日志 + Observer 事件总线聚合流 |

新增分组接口（原有 `/api/*` 全部保留、行为等价）：
`/api/config`、`/api/gateway?gw=`、`/api/events`、`/api/routes`。

集中凭证管理接口：`GET /api/credentials`（列出槽位 + 引用关系）、
`POST /api/credentials`（`action`: `list` / `upsert` / `reveal` / `delete` / `add_blank`）。
key 仅以 DPAPI 密文落盘，任何列表/展示接口都不返回明文，仅返回可比对同 key 的指纹。

---

## 六、验收结果（2026-11-13）

| # | 项目 | 结果 |
|---|---|---|
| 1 | 原项目源码/配置 0 改动 | PASS（运行时日志/统计由原进程自写，与本次无关） |
| 2 | 四组件 healthz + 增强标识 | PASS 4/4 |
| 3 | 端点行为等价 | PASS 15/15 |
| 4 | Anthropic / Gemini / Ollama | PASS 3/3 |
| 5 | 缓存 MISS→HIT | PASS |
| 6 | Fusion 3 模型 + judge | PASS |
| 7 | 面板 Tab + 分组接口 | PASS（验收时为 6 Tab，现已扩至 8 Tab：新增 TTS、凭证管理） |
| 8 | 端口可配置 + 两套同时在线 | PASS |
| 9 | 停用标识一致性（core 1.1.0 补强） | PASS 见第八节 |

---

## 七、目录结构

```
Enhanced Gateways/
├─ config\enhanced-config.json     # ★ 端口/能力唯一配置源
├─ core\                           # ★ 新增统一分层骨架
│   ├─ config.py     统一配置/端口解析 (Singleton + Repository)
│   ├─ router.py     端点注册表 (Registry)
│   ├─ middleware.py 请求管道 (Chain / Strategy / Template Method)
│   ├─ protocols.py  多协议适配 (Adapter)
│   ├─ cache.py      响应缓存 (Decorator + Repository)
│   ├─ fusion.py     多模型融合 (Strategy + Mediator)
│   ├─ events.py     事件总线 (Observer)
│   ├─ repo.py       状态原子读写 (Repository)
│   ├─ availability.py  ★ 停用标识唯一判断 (组/成员 enabled)
│   └─ port_cli.py   端口命令行 (给 bat / PowerShell 用)
├─ shared\            # 复制: gw_core / crypto_dpapi / novai_quota / auto_discover
│   └─ env.local.bat  # 独立密钥副本
├─ enh_state\         # 运行时: 缓存、事件状态
├─ llm\ image\ video\ tts\ control-panel\   # 五组件（复制 + 接入 core；tts 为新增）
├─ docs\                           # 全部 md 文档（README / SECURITY / 使用说明 / 架构说明…）
├─ scripts\                        # 7 个一键 bat（启动/停止/同步/监控/ComfyUI）
└─ tools\                          # check-gateways.ps1 / watch_gateways.py / dead-models.json
```

> 目录下其余 `使用说明.md`、`使用说明-图片与视频网关.md`、`三网关API使用示例.md` 是复制自原项目 `E:\<用户名>\AI\gateways` 的历史文档（原项目端口 **8787/8788/8789**）；
> 为与本增强版一致，已统一改写为本仓库实际端口：LLM **8797**、图片 **8798**、视频 **8799**、控制面板 **8897**。
> `使用说明-TTS语音网关.md` 是本增强版新增文档（2026-11-15，TTS 端口 **8796**），不属于复制的历史文档。
> 原项目可并行运行，互不影响。

---

## 八、停用标识治理（core 1.1.0）

### 标识形态

组（group）和成员（member）都可以带 `enabled` 字段，**缺省 = 启用**：

```jsonc
{ "name": "zhipu-image", "enabled": false, "members": [...] },   // 整组停用
{ "model": "xxx", "enabled": false,
  "disabled_reason": "PAID: ...", "disabled_at": "..." },        // 单成员停用(巡检写入)
```

`no_auto_enable` 不是停用标识，而是「禁止巡检自动恢复」的元数据（防止把按量计费
模型探测成功后误启用）。巡检会写 `enabled=false` + `disabled_reason` / `disabled_at`。

### 唯一判断入口

`core/availability.py` 提供 `is_disabled` / `is_enabled` / `active_groups` /
`active_members` / `iter_active` / `callable_model_ids`。**所有「能不能被调用、
该不该对外暴露」的判断都走这里**，四个判断点共用同一套语义：

| 判断点 | 作用 |
|---|---|
| `build_candidates()`（三网关） | 真正发起上游调用前的候选集，双重过滤 |
| `/v1/models`、`/api/tags` | 对外模型列表 |
| `/status` | 面板的成员/组统计 |
| 运行时巡检 `run_health_check` | 跳过停用组，不再白耗探测额度或复活手工停用成员 |

兼容手写配置里的 `false` / `0` / `"false"` / `"no"` / `"off"` / `"disabled"`；
旧代码用 `x.get("enabled") is False` 严格判断，写成 `0` 或 `"false"` 会**停用失效**，
请求会真的打到已停用或计费模型上。

### 修复前后实测

| 网关 | 修复前 `/v1/models` | 真实可调用 | 修复后 |
|---|---|---|---|
| LLM | 283（57 个幽灵） | 226 | **226** |
| 图片 | 39（34 个幽灵） | 5 | **5** |
| 视频 | 3（2 个幽灵） | 1 | **1** |

### 当前边界（有意保留，未改对外契约）

- **显式指定一个已停用模型**：不会被调用（`exact` 从候选集里找不到），
  仍会 fallback 到其它启用模型。实测请求 `MedAIBase/AntAngelMed`
  返回的是 `openai-fast`。**从 core 1.2.0 起不再「静默」**：响应头
  `X-Enhanced-Route-Changed: true` 与响应体 `enhanced_route` 字段会明确标注
  「已改路由」（见第九节）。若需要「明确报 404 + 停用原因」，属于对外行为变更，
  仍未开启。
- **响应缓存 TTL 内**：命中缓存时不产生上游调用，因此不重新校验停用状态；
  缓存 TTL 默认 600s，过期后自然与新状态一致。命中时路由标注按当前请求重新生成，
  且缓存条目里保存了首次的实际服务者，标注不会漂移。

---

## 九、路由变更审计 /「已改路由」标注（core 1.2.0）

### 要解决的问题

停用治理保证了「停用模型绝不会被调用」，但客户端显式指定停用模型时，网关会
**静默 fallback 到另一个模型**，调用方只能从响应体 `model` 字段猜，而
Anthropic / Gemini / Ollama 适配响应连这个字段都会写成请求模型，等于完全不可见。

### 新增分层

`core/routing.py`（Observer + 请求作用域 ContextVar + 纯函数 Strategy）：

```
inspect(请求模型, groups)   → 决策：是否显式指定 / 是否存在 / 是否停用 / 原因码
attach / report_via / detach → 请求作用域内收集「实际服务者」(member_key)
evaluate / headers_for / body_field → 纯函数生成标注，非管道路径也能复用
```

业务内核**零改动**：三个网关只在自己的增强层 `_eg_*_invoke` 里把已有的
`mk` 上报一次；`RouteAuditMW` 排在协议适配之后、缓存查询之前，由于 after 链
逆序执行，它的注入落在协议转换之后，因此多协议响应也不会丢字段。
流式 SSE 与视频异步任务这两条「不走管道」的路径，直接调用同一组纯函数。

### 对外标注

| 位置 | 内容 |
|---|---|
| 响应头 | `X-Enhanced-Route: rerouted`、`X-Enhanced-Route-Changed: true`、`X-Enhanced-Route-Status: REROUTED`、`X-Enhanced-Route-Requested-Model`、`X-Enhanced-Route-Resolved-Model`、`X-Enhanced-Route-Reason` |
| 响应体 | 仅改路由 / 指定模型不可用时注入顶层 `enhanced_route`：`label: "已改路由"`、`changed`、`requested_model`、`resolved_model`、`reason`、`group`、`disabled_reason`、`disabled_at`、`served_by` |
| 事件总线 | `route.changed` / `route.unavailable`，`GET /admin/enhanced` 的 `recent_route_changes` 与面板「日志事件」Tab 可查 |

正常响应**不注入任何响应体字段**，不破坏 OpenAI / Anthropic 兼容 schema。
开关在 `enhanced-config.json` 的 `route_audit`（`enabled` / `annotate_body` / `emit_events`）。

### 实测（2026-11-13，四组件重启后）

| 场景 | 结果 |
|---|---|
| LLM 显式请求停用成员 `MedAIBase/AntAngelMed` | 200，头 `REROUTED`，字段 `reason=model_disabled`，实际 `openai-fast` |
| 相同请求缓存 HIT | `X-Enhanced-Cache: HIT` 且标注保留，`resolved_model` 与首次一致 |
| Anthropic `/v1/messages` 复用同一请求 | 协议转换后字段仍在，字段与响应头一致 |
| 正常 `model=auto` | 不标 changed、不注入字段，仅基础 `X-Enhanced-Route: auto` |
| 图片指定停用组模型 `cogview-3-flash` | 400 + `X-Enhanced-Route: unavailable` + 字段 `group_disabled` |
| 视频默认模型停用（缺 prompt 的 400） | 字段 `reason=default_fallback`，未误标 changed |
| 四组件 `/healthz` | `core_version=1.2.0`，`route_audit` 配置可见 |
| 原项目 8788 / 8789 | 仍在运行，未受影响 |

验收脚本：`python enh_state/_route_audit_selftest.py`（21/21 纯函数）、
`python enh_state/_eg_route_verify.py --full`（30/30 HTTP 端到端）。
完整调用示例与参数表见 **《API调用示例与参数详解-Enhanced.md》**。
