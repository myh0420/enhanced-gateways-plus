# TTS 语音网关使用说明

把「文本转语音（TTS）」做成一个**独立的本地网关服务**（端口 **8796**），架构与 LLM / 图片 / 视频
三网关一致：复用 `shared/gw_core.py` 安全层与 `core/router` 注册式路由，纯 Python 标准库、零第三方依赖，
双击 bat 可用。

> **目录位置（2026-11-15 新增）**
> TTS 网关在本项目根目录下的 `tts\`：
> - `tts\tts-gateway.py` —— 服务本体
> - `tts\tts-config.json` —— 引擎链与端口配置
> - `tts\start-tts.bat` —— 独立启动脚本（含 keepalive 自动重启）
> - `tts\logs\tts-gateway.log` —— 运行日志（监控面板「日志 / 事件」Tab 自动读取此文件）
> 公共模块放在 `shared\`（`gw_core.py` / `crypto_dpapi.py`）；密钥优先存集中凭证库 `shared\credentials.json`（DPAPI 密文，`ref:` 引用），少数仍走环境变量的放 `shared\env.local.bat`。
> 本文里的 `tts\...`、`shared\...` 等路径均相对于本项目根目录（`E:\<用户名>\AI\Enhanced Gateways\`）。

> **🔒 网络安全（必读）**
> 本网关与 LLM / 图片 / 视频网关共用同一套安全层（`shared/gw_core.py`）：核心只绑 `127.0.0.1`、
> 启动器拒绝 `0.0.0.0`/公网直绑、跨机走 LAN 中继（`security.lan`）、入站/中继双 key 隔离。
> **不要**把 `tts-config.json` 里的 `host` 改成 `0.0.0.0` 做跨机暴露；跨机请按 LLM 网关文档
> 第 9.5 节启用 `security.lan` 中继。

---

## 一、端口与端点一览

| 项目 | 值 |
|---|---|
| 服务 | TTS 语音网关（`enhanced-tts-gateway`） |
| 端口 | **8796**（环回 `127.0.0.1`，由 `config/enhanced-config.json` 的 `ports.tts` 控制） |
| 启动脚本 | `tts\start-tts.bat`（或 `scripts\启动所有网关.bat` 一键拉起全部） |
| 配置文件 | `tts\tts-config.json` |
| 日志 | `tts\logs\tts-gateway.log` |
| PID 文件 | `tts\tts-gateway.pid`（启动写入，退出删除；重复启动会被单实例保护拦截） |

端点（OpenAI 兼容 + 运维端点）：

| 方法 | 路径 | 说明 |
|---|---|---|
| POST | `/v1/audio/speech` | **核心合成端点**：`input/voice/model/response_format` → 音频字节（默认 `audio/mpeg`） |
| GET | `/v1/audio/speech` | **探测端点**：返回 200（非 404），供 `finalize.py` 的合成前探测判定网关可用 |
| GET | `/healthz`、`/health` | 健康检查，含 `port`、`engines`、`core_version` 等 |
| GET | `/status` | **生效引擎链** `engine_chain` + **全部配置源状态** `sources`（含"待密钥 / 已停用"）、默认音色 / 格式；监控面板 TTS 页读此端点 |
| GET | `/v1/models` | 列出**真实模型 ID**：`tts-1`（通用入口）+ 各引擎的 `higgs-tts-v3` / `English_USA_Female_1` / `kokoro` / `zh-CN-XiaoxiaoNeural`，并带 `state` / `chain_index` 状态 |
| GET | `/activity` | 活动列表（占位，TTS 为无状态请求） |
| GET | `/admin/routes` | 当前路由表 |
| GET | `/admin/enhanced` | 增强能力标识 |
| GET | `/` | 根信息，列出全部端点 |

---

## 二、引擎链（主链路 + 兜底）

合成按 `tts-config.json` 的 `sources` 顺序依次尝试，**任一段失败自动落到下一段**（远端引擎若未配置密钥会被自动跳过，不打断流程）：

```
配置顺序 (tts-config.json 的 sources, 共 4 项):
  #1 bosonai      [已生效] 远端 Higgs TTS 3, $0.015/千字 + $10 试用额度, ref:boson#0 ✓
  #2 unrealspeech [已停用] 远端 Unreal Speech, enabled=false → 自动跳过
  #3 edge-tts     [已生效] 永久免费免密钥兜底（需联网）
  #4 kokoro       [已生效] 本地 Kokoro-82M v1.1-zh, 已安装并启用, 断网兜底

实际生效引擎链 (GET /status 的 engine_chain): bosonai → edge-tts → kokoro
```

> 配置源 ≠ 生效引擎：`enabled:false` 或缺密钥的远端源会被 `build_engines` 跳过，
> 不会进入合成链，也不会每次请求报错。`/status` 的 `sources` 列出**全部 4 项及其状态**，
> `engine_chain` 只列真正生效的，两者都在监控面板 TTS 页可视化。

| 配置顺序 / 状态 | 引擎 | 类型 | 说明 |
|---|---|---|---|
| #1 `已生效`（主链路） | `bosonai` | `openai` | 远端 OpenAI 兼容 TTS（BosonAI **Higgs TTS 3**，真实模型名 `higgs-tts-v3`；**按量计费 $0.015/千输入字符、新账户送 $10 试用额度（12 个月过期，无需绑卡）、100+ 语言含中文**）。基址 `https://api.boson.ai/v1`，key 取自 `ref:boson#0`（集中凭证库 `shared/credentials.json`，2026-11-16 归集；原 `BOSON_API_KEY` 环境变量已废弃）。**不传 voice、用默认音色**（`omit_voice:true`）；`model_override` 把通用 `tts-1` 映射到 `higgs-tts-v3`。未配置 key 时自动跳过 |
| #2 `待密钥` | `unrealspeech` | `unrealspeech` | 远端 TTS（25 万字免费额度、免绑卡），当前基址 `https://api.v7.unrealspeech.com`（**V7 legacy，仅英文音色**），key 取自 `UNREAL_API_KEY`。**填 key 并重启即自动升为"已生效"**。注意：官方 **V8 端点支持中文音色**（Mei / Lian / Wei / Jian 等），但 V8 返回格式不同，需另做适配，详见第八节 |
| #3 `已生效`（在线兜底） | `edge-tts` | `edge-tts` | 微软 Edge 在线 TTS，**免费、免密钥、免大模型额度**，音色丰富（如 `zh-CN-XiaoxiaoNeural`）；主链路不可用且仍联网时的首选兜底 |
| #4 `已生效`（离线兜底） | `kokoro` | `openai`（本地） | **本地已安装** Kokoro-82M v1.1-zh int8 ONNX（Apache 2.0，**永久免费 + 可商用 + 无云端账号/密钥**），`kokoro-onnx` CPU 推理，端点 `http://127.0.0.1:8880/v1`。`enabled:true` 且排在链尾，只在 bosonai 与 edge-tts 都失败（如断网）时启用，**不抢占常规中文配音** |

- **默认音色**：`zh-CN-XiaoxiaoNeural`（可在 `tts-config.json` 的 `default_voice` 改）
- **默认格式**：`mp3`（支持 `mp3/wav/opus/aac/flac/ogg/pcm/m4a`；非 mp3 走 ffmpeg 转封装，ffmpeg 缺失时回退 mp3）

> **⚠️ 关于主链路（2026-11-15 实测）**：本机 agnes 账户的 `/v1/models` 目录里**没有任何 TTS/audio 模型**
> （只有 LLM / 图片 / 视频），所以 agnes 无法作为 TTS 主链路，已从 `sources` 移除。
> 现主链路为 **BosonAI Higgs TTS 3**，已接入并**实测通过**（POST `/v1/audio/speech` 经网关成功用 `engine=bosonai` 合成中文 MP3）。
> 注意两点坑：① 真实模型名是 **`higgs-tts-v3`**（不是 `higgs-tts-3`），网关用 `model_override` 把通用 `tts-1` 自动映射过去；
> ② BosonAI **不认标准 voice 名**（如 `zh-CN-XiaoxiaoNeural`），网关对该引擎设 `omit_voice:true`，不传 voice 用其默认音色即可正常出声。
>
> **关于"免费"的纠偏（重要）**：BosonAI Higgs TTS 3 **不是永久免费**。其官方定价为
> **输入文本 $0.015 / 1000 字符**（中文一字算一字符），生成的音频本身不再二次收费；新账户赠 **$10 试用额度**
> （无需绑卡，自领取起 12 个月过期，约折合 66 万字符）。额度用尽后需充值，否则返回 `429 insufficient_quota`。
> 真正"永久免费、无账号、无 key、无付费"的是 **edge-tts**（免费但需联网）与本地 **Kokoro**（已安装，完全离线、可商用）。若你要的是"纯免费远端 API"，
> 可考虑带月额度上限的免费档（如 Azure TTS 50 万字符/月、AWS Polly 500 万字符/月、Google Cloud TTS 100 万字符/月，多数需绑卡）。
> 另外 Higgs TTS 3 权重为 Research/Non-Commercial 许可，**商用变现需商业许可或署名 Boson 的 Creator Use Grant**，投稿/变现前留意。
>
> **Unreal Speech（已接适配引擎，当前"待密钥"）**：新用户有 **25 万字符免费额度**、注册无需信用卡（社区文档口径，以官网注册页为准）。
> 当前配置指向 **V7 legacy 端点**，只有英文音色（VoiceId 如 `English_USA_Female_1`）；
> **官方 V8 端点其实支持中文音色**（Mei / Lian / Ting / Jing / Wei / Jian / Hao / Sheng），但 V8 的响应格式与 V7 不同，
> 需另做适配器才能用。key 申请步骤与 V8 升级说明见**第八节**。
>
> **本地 Kokoro（2026-11-15 已完整安装并启用，链尾离线兜底）**：模型与依赖全在 `E://<用户名>//AI//kokoro-local//`
> （独立 venv + 127MB 中文量化 ONNX + 52MB 音色包，共 103 音色），**无需再下载或激活**。
> 实现为 `kokoro-onnx` + 自建 OpenAI 兼容服务 `kokoro_server.py`（端口 8880）：不用 torch、不用 Docker、
> 不用系统级 espeak-ng，Python 3.13 原生可跑（CPU 推理，4.4 秒中文约 2.6 秒合成完，快于实时）。
> **纠正旧文档的错误指引**：`kokoro-fastapi` 不在 PyPI，`pip install kokoro-fastapi` 必然失败；官方仓库需 Git clone，
> 而本机 Git 被代理阻断、HuggingFace 直连也不通。现方案走 `kokoro-onnx`（国内 PyPI 镜像）+ `hf-mirror.com`（模型），绕开这两点。
> 中文音色 `zf_001`（女）/ `zm_*`（男）；网关默认音色 `zh-CN-XiaoxiaoNeural` 会被本地服务自动映射为 `zf_001`，
> 语言码自动切到 `cmn`。停用：把 `tts-config.json` 里 kokoro 的 `enabled` 改回 `false` 并重启 TTS 网关。

---

## 三、配置文件 `tts-config.json`

```json
{
  "host": "127.0.0.1",
  "port": 8796,
  "log_path": "logs/tts-gateway.log",
  "default_voice": "zh-CN-XiaoxiaoNeural",
  "default_format": "mp3",
  "security": {
    "bind_mode": "loopback",
    "inbound_auth": { "enabled": false, "header": "Authorization", "scheme": "bearer" },
    "lan": { "enabled": false, "host": "0.0.0.0", "port": 8795, "lan_key": "", "client_key": "" }
  },
  "sources": [
    { "name": "bosonai", "type": "openai",
      "base_url": "https://api.boson.ai/v1",
      "api_key": "ref:boson#0",
      "default_model": "higgs-tts-v3",
      "model_override": "higgs-tts-v3",
      "omit_voice": true },
    { "name": "unrealspeech", "type": "unrealspeech",
      "base_url": "https://api.v7.unrealspeech.com",
      "api_key_env": "UNREAL_API_KEY",
      "default_model": "English_USA_Female_1",
      "enabled": false },
    { "name": "edge-tts", "type": "edge-tts" },
    { "name": "kokoro", "type": "openai",
      "base_url": "http://127.0.0.1:8880/v1",
      "api_key_env": "", "enabled": true,
      "default_model": "kokoro" }
  ]
}
```

- 想**加一个 OpenAI 兼容的远端 TTS 主链路**：在 `sources` 数组最前面加一项
  `{"name": "...", "type": "openai", "base_url": "https://<你的TTS基址>/v1", "api_key": "ref:<槽位>", "default_model": "<模型名>"}`；`api_key` 支持 `ref:` / `ENC[...]` / `env:XXX` / 明文，旧 `api_key_env`（纯变量名）仍兼容；
  只要它实现 OpenAI 兼容的 `POST /audio/speech` 即可，无需改代码（可加 `model_override` 映射模型名、`omit_voice:true` 让引擎用默认音色）。
- 想**加 Unreal Speech / 本地 Kokoro** 这类非 OpenAI 形态或本地引擎：前者用 `type:"unrealspeech"`（已实现），后者用 `type:"openai"` 指向本地端点（Kokoro 已示例）；都不用改网关代码。
- 想**彻底离线**（断网也能配音）：保留 `kokoro`，把 bosonai / unrealspeech / edge-tts 设为 `"enabled": false` 或删除，此时引擎链只剩本地 Kokoro。
- 想**只用 edge-tts**（免远端账号、但仍需联网）：把 bosonai / unrealspeech / kokoro 三项删掉或设为 `"enabled": false`。

---

## 四、启动与停止

### 启动（独立）
双击 `tts\start-tts.bat`。脚本会：读 `EG_TTS_PORT`（默认 8796）→ 调用 `shared/env.local.bat`（兼容仍走环境变量的旧变量，如 `UNREAL_API_KEY`）→ 启动 `tts-gateway.py` → 带 `.stop-gateway` 哨兵 + keepalive 自动重启（进程异常退出会拉起）。
Boson key 不再从 `env.local.bat` 读，而是由网关经 `ref:boson#0` 从集中凭证库解密。

### 启动（全套）
双击 `scripts\启动所有网关.bat`，它会在 image / video 之后拉起 TTS 窗口
（`TTS-Gateway-8796`），并把 `EG_TTS_PORT` 默认设为 8796。

### 启动（仅核心四网关）
双击 `scripts\启动核心网关.bat`。它按端口依次拉起 LLM / 图片 / 视频 / **TTS** 四个网关
+ 控制面板 + 桌面监控窗口，**不碰** ComfyUI 8188 与 image/video adapter 8198/8199。
TTS 对应的窗口标题是 `TTS-Gateway-8796`；若 8796 已在监听则跳过，不会重复启动。
（2026-11-15 修正：此脚本此前漏了 TTS，只拉起三个网关。）

### 本地 Kokoro（离线兜底，端口 8880）
双击 `tts\start-kokoro.bat`；`启动核心网关.bat` / `启动所有网关.bat` 检测到
`E://<用户名>//AI//kokoro-local//venv` 与模型文件后会**自动拉起**（窗口标题 `Kokoro-TTS-8880`）。
该服务带 `.stop-gateway` 哨兵 + keepalive；两个停止脚本已把 8880 纳入端口列表并会写
`kokoro-local\.stop-gateway`，所以停止后不会被复活。
健康检查：`curl --noproxy * http://127.0.0.1:8880/healthz`（返回 `"voices":103` 即就绪）。

### 停止
- 双击 `scripts\停止所有网关.bat`（会给 `tts` 目录写 `.stop-gateway` 哨兵并关闭 8796 端口）；
- 或双击 `scripts\停止核心网关.bat`：同样把 8796 纳入停止端口列表并给 `tts` 写哨兵。
  **哨兵不可省**，否则 `start-tts.bat` 的 keepalive 会在进程被杀后立刻把 TTS 复活；
- 或在 TTS 窗口按 `Ctrl+C`。PID 文件 `tts/tts-gateway.pid` 会在退出时自动删除。

> 端口优先级（从高到低）：环境变量 `EG_TTS_PORT` → `config/enhanced-config.json` 的 `ports.tts`
> → 同文件 `defaults.tts` → 内置默认 `8796`。改端口后需重启 TTS 组件。

---

## 五、客户端调用示例

### 1) 合成语音（OpenAI 兼容）
```bash
curl --noproxy * -s -X POST http://127.0.0.1:8796/v1/audio/speech \
  -H "Content-Type: application/json" \
  -d '{"input":"你好，这是一条测试语音。","voice":"zh-CN-XiaoxiaoNeural","model":"tts-1","response_format":"mp3"}' \
  -o out.mp3
```
返回 `200 + audio/mpeg` 二进制音频；全部引擎失败时返回 `502`。

### 2) 探测网关是否可用（finalize.py 用的就是这个）
```bash
curl --noproxy * -s http://127.0.0.1:8796/v1/audio/speech
# -> {"ok": true, "service": "enhanced-tts-gateway", "engines": ["bosonai","edge-tts","kokoro"], ...}
```

### 3) Python（urllib，无需第三方库）
```python
import json, urllib.request
url = "http://127.0.0.1:8796/v1/audio/speech"
req = urllib.request.Request(url, data=json.dumps(
    {"input": "你好", "voice": "zh-CN-XiaoxiaoNeural", "model": "tts-1", "response_format": "mp3"}
).encode(), headers={"Content-Type": "application/json"})
with urllib.request.urlopen(req, timeout=60) as r:
    audio = r.read()   # mp3 bytes
```

---

## 六、与 `shuohao-studio-next` 的集成（finalize.py）

短剧流水线 `E:\<用户名>\AI\shuohao-studio-next\scripts\finalize.py` 的 `--tts gateway` 模式
依赖本网关提供 `/v1/audio/speech`：

- 合成前先 **GET 探测** `http://127.0.0.1:8796/v1/audio/speech`：
  - 返回 **非 404** → 判定网关可用，逐行合成配音；
  - 返回 **404**（旧文本网关 8797 没有该端点）→ 跳过整集配音并告警（旧行为）。
- 合成时按 OpenAI 兼容契约 `POST {input, voice, model:"tts-1", response_format:"mp3"}` → 音频字节。
- 可用环境变量 `TTS_GATEWAY` 覆盖基址（默认即 `http://127.0.0.1:8796`）。

> 因此：**先启动本 TTS 网关（8796），再跑 `finalize.py --tts gateway`**，配音才会真正合成，
> 不会再被误判为「网关不可用」而整集跳过。

---

## 七、排错

| 现象 | 原因 / 处理 |
|---|---|
| 端口 8796 起不来，日志报「单实例保护」 | 上一次进程没正常退出，残留 `tts/tts-gateway.pid`。删掉 PID 文件后重启动 |
| 全部引擎失败 → `502` | 检查 `sources` 是否至少配了 `edge-tts`；edge-tts 需要能访问微软在线 TTS（联网） |
| 远端引擎在面板显示「待密钥」 | 该源凭证未配置。在面板「模型管理 → 密钥管理」把它绑定到凭证库槽位（也可在 `shared/env.local.bat` 填旧式变量名），保存后自动重启生效 |
| 远端引擎报 `401 Invalid API key` | key 无效或额度用尽；到面板「凭证管理 → 显示明文」核对凭证库槽位（Boson 为 `boson#0`）里的值是否完整 |
| 非 mp3 格式请求却收到 mp3 | 本机无 ffmpeg，已按设计回退 mp3；装 ffmpeg 后可正常转 wav/opus 等 |
| 监控面板 TTS 日志空白 | 面板读 `tts-config.json` 的 `log_path`（即 `logs/tts-gateway.log`）；确认网关已启动且产生日志 |
| 面板里看不到 TTS / 引擎链 | `control-panel/server.py` 改动后**必须重启面板进程**；只刷新浏览器无效（旧进程仍只聚合 3 个网关） |

---

## 八、Unreal Speech key 申请与 V8 中文支持

### 8.1 申请步骤（免费档）

1. 打开 [unrealspeech.com](https://unrealspeech.com) → **Sign up**，用邮箱注册。
   多个第三方集成文档明确写 "No credit card required for free tier"（免费档无需信用卡）；注册页若改版，以页面实际要求为准。
2. 登录后进 **Dashboard**，**切换到 Dev / Developer view**（社区集成脚本特别强调这一步：普通视图只显示用量，不显示 key），
   复制 API Key（形如 `sk_...`）。
3. 推荐在面板「凭证管理」新建槽位（如 `unreal#0`）填入 Unreal key，再把 TTS 的 `unrealspeech` 源 `api_key` 写成 `ref:unreal#0`，保存后自动重启生效。
   旧方式仍兼容：在 `shared/env.local.bat` 追加一行（本地密钥文件，不要提交 git / 不要外发）：

   ```bat
   set UNREAL_API_KEY=你的key
   ```

4. 重启 TTS 网关：双击 `tts\start-tts.bat`，或在监控面板 TTS 页点「重启」。
5. 验证：

   ```bash
   curl --noproxy * -s http://127.0.0.1:8796/status
   ```

   `sources` 里 `unrealspeech` 的 `state` 应由 `no_key` 变为 `active`，`engine_chain` 变为
   `bosonai → unrealspeech → edge-tts → kokoro`；监控面板 TTS 页会同步刷新状态卡。

> **注意**：bosonai 是配置顺序 #1 且当前可用，所以**正常合成不会走到 unrealspeech**（只在主链路失败时才轮到它）。
> 想单独验证 Unreal 能否出声，可临时给 bosonai 源加 `"enabled": false` 后重启，测完改回。

### 8.2 免费额度 / 商用口径（2026-11-15 核实）

- 免费档：新用户 **25 万字符免费额度**（多个第三方资料一致）。官方定价页只列
  **Enterprise $4,999/月（含 6.25 亿字符）** 与 **超出 $8 / 100 万字符**。
  **之前对话/文档里写的「25 万字 / 月」没有官方依据** —— 按「一次性赠送额度」理解更稳妥，以控制台 Usage 页为准。
- 免绑卡：社区文档写免费档无需信用卡，官方页面未明示，注册时以实际为准。
- 商用：第三方资料称**免费档发布音频需署名**，付费档可商用；投稿/变现前请核对其 Terms。
- 端点形态：`/stream`（≤1000 字符，返回原始音频字节）、`/speech`（≤3000 字符，返回音频 URL + 时间戳）、
  `/synthesisTasks`（≤50 万字符，异步）。

### 8.3 关于中文：V8 纠正

- 之前说「Unreal Speech 只有英文音色」是**按 V7 / 旧资料**讲的，不准确。
- 官方 **V8**（`https://api.v8.unrealspeech.com`）的 VoiceId 列表含
  **中文女声 Mei / Lian / Ting / Jing**、**中文男声 Wei / Jian / Hao / Sheng**，
  以及西 / 法 / 印地 / 意大利 / 葡萄牙语等 40+ 音色（基于 Kokoro 引擎）。
- 但 V8 的 `/speech` 返回**公开音频 URL**（不是 V7 那种 `AudioResults[0].Audio` base64），
  `/stream` 返回原始字节。本网关当前 `unrealspeech` 适配器是按 **V7 JSON + base64** 写的，
  **直接把 `base_url` 改成 v8 会解析失败**。
- 若要用中文：拿到 key 后可把适配器改成 V8（`/stream` 取原始字节，或 `/speech` 取 URL 再下载），
  再用 `Mei` / `Wei` 实测中文合成。**没有 key 无法做真实性验证，故暂未改动协议。**

---

## 九、监控面板中的 TTS（2026-11-15 补齐）

面板端口 **8897**。此前只聚合 llm / image / video 三网关，且前端仍是旧页面，TTS 完全不体现；现已补齐：

| 位置 | 展示内容 |
|---|---|
| 侧栏 | 新增「TTS 语音」Tab（共 4 个组件页） |
| 总览 → 网关健康 | 4 张健康卡（TTS 卡显示「引擎 N 个」而非「成员 -」），CSS 由 3 列改 4 列 |
| TTS 页 → 网关卡片 | 端口 8796、启停 / 重启按钮、当前 `engine_chain` |
| TTS 页 → 引擎链 / 模型源 | 按配置顺序列出**全部 4 个源**：`● 已生效` / `○ 待密钥` / `○ 已停用` / `○ 未加入`，附模型名、基址、原因、链路位次 |
| 日志 / 事件 Tab | 下拉新增「TTS 语音网关」，读 `tts/logs/tts-gateway.log` |
| 模型管理 Tab | 下拉新增「TTS 语音网关」，**功能与 llm/image/video 完全一致**：4 个引擎源按链路顺序展示，可折叠 / 全部展开收拢；支持「+ 添加模型」「+ 添加引擎源」、模型缩写/启停/删除、整组启停/删除、密钥管理（显示明文 / 删除 / 轮换），另有 TTS 特有「↑ 上移 / ↓ 下移」调整优先级；保留真实模型名、状态徽标、链路位次与原因说明 |

数据来源：`GET 8796/status` 的 `engine_chain` + `sources`。网关新增 `_source_states()`，
把「停用 / 缺密钥」的源也一并返回，面板才能显示完整配置状态而不只是生效链。

> **「模型管理」Tab 里为什么需要适配层**：TTS 配置是 `sources`（引擎链）而不是
> `groups`（模型组 + 凭证池），硬套模型组的写操作会往配置里塞 `groups` 键把结构写坏。
> 后端 `tts_manage_view()` / `_do_manage_tts()` 把「模型组 / 模型 / 凭证」这套通用语义
> **完整翻译成 sources 字段**，所以页面功能与 llm/image/video 一致，不再有任何隐藏按钮：
> - 一个引擎源 = 一个模型组；`default_model` 与可选 `models` 清单 = 组内模型。增删/启停/改缩写后
>   自动同步网关实际读取的 `default_model` / `model_override`；`api_key`（`ref:` 凭证库引用）/ `api_key_env`（旧式变量名）= 凭证引用；
> - 支持 `add_group` / `add_model`（目标源不存在时智能新建）/ `remove_model` / `toggle_model` /
>   `update_model` / `toggle_group` / `remove_group` / `move_group` / `reveal_credential` /
>   `remove_credential` / `upsert_credential` 共 11 个动作；负向输入（重复名、非法 type、
>   远端缺 base_url、链首上移）均返回明确错误且不写盘；
> - 每次保存走 `_commit()`，落盘后**自动重启 TTS 网关生效**，无需手动重启；
> - TTS 密钥支持四种来源（2026-11-16 起与其余网关一致纳入集中凭证库）：`ref:<槽位>`（推荐，如 Boson 用 `ref:boson#0`）、`ENC[...]`（DPAPI 密文）、`env:变量名`、明文（面板写入 `shared/env.local.bat`）；旧 `api_key_env`（纯变量名）仍兼容；
>   `reveal_credential` 对 `ref:` 从凭证库解密显示实际值，对 `env:`/明文读 `shared/env.local.bat`；
>   key 本体（明文或密文）都不写进 `tts-config.json`，配置里只存引用；
> - `move_group`（↑/↓）是 TTS 特有：引擎链顺序即回退优先级，调整后重启立即生效。
>
> 改动 `control-panel/server.py` 后**必须重启面板进程**；`index.html` 每次请求实时读盘，
> 改前端只需浏览器刷新。上述 11 个动作均已做「执行 → 校验 → 撤销 → 再校验」往返实测，
> 生产配置与密钥文件在测试后按快照还原。
>
> 网关侧 `GET /v1/models` 也已改为返回**真实模型 ID**（旧实现把所有引擎都笼统标成 `tts-1`，
> 导致外部按 OpenAI 模型列表读取时看不到 TTS 模型），并附带 `state` / `chain_index` 便于区分状态。
>
> 注意：`shuohao-studio-next/config/models.json` 是**另一个项目**的模型中心（只管 llm / image / video 三模态，
> `$description` 明确如此），TTS 不在其职责范围内，本网关不读写它；`finalize.py --tts gateway` 直连 8796。
