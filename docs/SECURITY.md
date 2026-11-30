# SECURITY.md — 脱敏说明与新机器配置指南

本文件说明本仓库的脱敏范围，以及在一台**全新机器**上 clone 之后，如何补齐密钥与本地路径、把四个网关跑起来。

---

## 1. 脱敏原则

本仓库只包含**源码 + 配置结构 + 文档**，不包含任何真实凭证、运行时状态或生成产物。

| 类别 | 处理方式 |
|---|---|
| 真实 API Key / 凭证库 / 明文密钥文件 | **不入库**，由 `.gitignore` 排除，见第 2 节 |
| 本机用户名路径（`E:\<用户名>\...`、`C:\Users\<用户名>\...`） | 文档中统一写作 `<用户名>` 占位符；脚本中改为 `%USERPROFILE%` / `%~dp0` 相对路径等动态方式 |
| 备份、快照、日志、PID、key-stats、图片/视频/音频产物 | 不入库 |

**提交前已做两道终检**：`git add` 干跑 + 真实暂存后，逐个扫描文件内容中的 `bai-` / `sk-` / `ENC[...]` 真实密钥前缀，确认零命中。当前仓库里的 `sk-REPLACE_WITH_YOUR_REAL_KEY_EXAMPLE` 等均为占位示例。

> 仓库地址：`https://github.com/myh0420/enhanced-gateways`（私有）。默认分支 `main`。

---

## 2. 不入库的文件（需在本机自行创建）

以下文件被 `.gitignore` 排除，**clone 后不存在**，必须按第 3 节补齐：

| 文件 | 作用 | 敏感级别 |
|---|---|---|
| `shared/credentials.json` | 集中凭证库（DPAPI 密文槽位） | 高（含加密后的 key） |
| `shared/env.local.bat` | 环境变量形式的明文 key | 高（明文） |
| `**/*.bak`、`config-backups-*`、`doc-port-backups-*` | 各类备份快照 | 中 |
| `**/usage-state.json`、`**/novai-daily.json*`、`**/*.pid`、`**/.stop-gateway` | 运行时状态 | 低 |
| `logs/`、`**/outputs/`、`*.png/*.mp4/*.mp3` 等 | 日志与生成产物 | 低 |

模板文件 `shared/env.template.bat` 已入库，可直接复制使用。

---

## 3. 新机器首次配置（三步）

### 步骤 1 — 复制环境变量模板

```
copy shared\env.template.bat shared\env.local.bat
```

编辑 `shared\env.local.bat`，把用到的变量填上你自己的 key（格式 `set XXX=你的key`）；
用不到的变量可以留空或删行。各网关启动脚本会自动 `call` 这个文件。

### 步骤 2 — 建集中凭证库并填 key（推荐用面板，也可用命令行）

主链路的 key 都放在 **集中凭证库** `shared/credentials.json`，配置里用 `ref:<槽位id>` 引用，
不再把 key 复制进各网关配置。填一次，所有引用它的组都能用。

**方式 A · 控制面板（最省事）**

1. 先启动监控面板（见步骤 3），打开 `http://127.0.0.1:8897/`；
2. 进入「凭证管理」Tab → 新增/轮换槽位，填入明文 key；
3. 面板会用 DPAPI 加密后写入 `shared/credentials.json`，并自动重启引用该槽位的网关使其生效。

**方式 B · 命令行（无面板时）**

在项目根目录执行（把 `<你的key>` 换成真实值）：

```bat
python -c "import sys;sys.path.insert(0,'shared');import crypto_dpapi as c;c.cred_upsert('agnes#0','<你的key>',provider='agnes',label='agnes 0')"
```

`cred_upsert` 会把明文加密后落盘；`'ENC[...]'` 开头的值原样保留；省略 `raw_value` 表示只改元数据。
其他可用接口：`cred_list()` / `cred_get_value(槽位)` / `cred_delete(槽位)` / `resolve_credential_value(value)`。

> **重要**：DPAPI 加密绑定「当前 Windows 用户 + 当前机器」。因此 `credentials.json` 
> 不能直接拷到别的机器/账户解密——新机器必须重新用上面的方式填 key。这也是它不入库的原因之一。

### 步骤 3 — 启动

双击 `scripts\` 目录下的 `.bat`（或在对应网关目录内运行）：

| 脚本 | 作用 | 端口 |
|---|---|---|
| `启动核心网关.bat` | LLM + 图片 + 视频 + TTS + 面板 + Kokoro | 8797 / 8798 / 8799 / 8796 / 8897 / 8880 |
| `启动所有网关.bat` | 核心网关 + ComfyUI 等本地组件 | 同上 + 8188 / 8198 / 8199 |
| `control-panel/start-panel.bat`（若有） | 单独启动监控面板 | 8897 |
| `停止核心网关.bat` / `停止所有网关.bat` | 停止对应进程 | — |

启动后自检：

```
curl http://127.0.0.1:8797/healthz
curl http://127.0.0.1:8798/healthz
curl http://127.0.0.1:8799/healthz
curl http://127.0.0.1:8796/healthz
curl http://127.0.0.1:8897/api/healthz
```

---

## 4. 凭证库槽位与变量对照

配置里的 `groups[].credentials[].value = ref:<槽位>` 已经写好并入库，
你**不需要改配置**，只需把 key 填进同名槽位即可。

### 4.1 主链路（集中凭证库 `ref:` 槽位）

| 槽位 id | provider | 对应服务 |
|---|---|---|
| `agnes#0` / `agnes#1` / `agnes#2` | agnes | Agnes（多 key 轮换池） |
| `zhipu#0` / `zhipu#1` | zhipu | 智谱（多 key 轮换池） |
| `requesty#0` | requesty | Requesty 路由 |
| `unorouter#0` | unorouter | UnoRouter 路由 |
| `nvidia#0` | nvidia | NVIDIA Build（LLM，`managed:true`、RPM 40） |
| `modelscope#0` | modelscope | ModelScope |
| `freetheai#0` | freetheai | FreeTheAI |
| `novai#0` | novai | NovAI |
| `amd#0` | amd | AMD 免费端点 |
| `internai#0` | internai | InternAI |
| `boson#0` | boson | BosonAI Higgs TTS 3（TTS 网关使用，试用额度） |

### 4.2 环境变量形式（`env.local.bat` 中的变量）

少数凭证走环境变量引用（`env:XXX`），或作为 key 的兜底来源：

```
AGNES_API_KEY   DASHSCOPE_API_KEY   FREETHEAI_API_KEY   MODELSCOPE_API_KEY
NOVAI_API_KEY   NVIDIA_API_KEY      REQUESTY_API_KEY    UNOROUTER_API_KEY
ZHIPU_API_KEY
```

### 4.3 凭证 value 的四种写法（解析优先级由 `crypto_dpapi.resolve_credential_value()` 统一处理）

| 写法 | 示例 | 说明 |
|---|---|---|
| `ref:` | `ref:agnes#0` | **推荐**。引用集中凭证库槽位，读库解密 |
| `ENC[...]` | `ENC[AQAAANCM...]` | DPAPI 密文，绑定当前用户+机器 |
| `env:` | `env:AGNES_API_KEY` | 从环境变量 / `env.local.bat` 读取 |
| 明文 | `sk-xxx` | 直接写（不推荐，会泄露 key） |

---

## 5. TTS 网关特别说明

TTS 网关（8796）的引擎链为 `bosonai → edge-tts → kokoro`（`unrealspeech` 默认禁用）：

- **`bosonai`**：主链路，key 走集中凭证库 `ref:boson#0`（已在 `tts/tts-config.json` 配好）。
  按第 2 节方式往 `boson#0` 槽位填入你的 Boson key 即可。BosonAI 为**试用额度**（非永久免费）。
- **`edge-tts`**：微软免费 TTS，免密钥、永久免费，作为在线兜底。
- **`kokoro`**：本地离线兜底（8880），免密钥，模型与 venv 在 `../kokoro-local/`（相对项目根）。
  启动脚本 `tts/start-kokoro.bat` 会自动拉起；未安装时可只用前两段引擎。

TTS 密钥的四种来源（`api_key` 字段）与 LLM 一致，均支持 `ref:` / `ENC` / `env:` / 明文。
旧的 `api_key_env`（纯变量名）仍向后兼容。

---

## 6. 本机路径占位符说明（`<用户名>`）

文档中的 `<用户名>` 指你的 **Windows 登录用户名**（原作者本机用户名已在提交前统一脱敏）。
例如 `E:\<用户名>\AI\Enhanced Gateways` 表示项目根目录，`C:\Users\<用户名>\.workbuddy\models.json`
表示用户级模型配置。

脚本中的功能性路径已改为动态方式，通常**无需手改**：

| 组件 | 动态方式 | 需要自定义时 |
|---|---|---|
| Python 解释器 | `where python` 优先，fallback 用 `%USERPROFILE%` | 保证 `python` 在 PATH，或改 fallback |
| 项目根目录 | `scripts\` 下 bat 用 `%~dp0..\`、`tools\` 下脚本用 `..\` 相对定位 | 随项目整体移动即可 |
| ComfyUI | `scripts\start-comfyui.bat` 用 `%~dp0..\..\..\comfyui` 等相对路径 | 设 `COMFY_HOME` 环境变量指向你的 ComfyUI |
| Kokoro | `start-kokoro.bat` 用 `KOKORO_LOCAL_ROOT`（默认 `%~dp0..\..\kokoro-local`） | 设 `KOKORO_LOCAL_ROOT` 环境变量 |
| ffmpeg（长视频拼接） | `video_long.py` 基于脚本位置相对定位 | 设 `WB_FFMPEG` 环境变量指向 ffmpeg 可执行文件 |
| models.json（Agnes/Kilo key 兜底） | `llm/gateway-config.json` 用 `%USERPROFILE%/.workbuddy/models.json`，代码侧展开 | 改配置里的 `models_json_path` |

---

## 7. 安全建议

1. **绝不要把** `shared/credentials.json`、`shared/env.local.bat` 或任何 `*.bak` 提交/分享。
   它们已被 `.gitignore` 排除；如手动 `git add -f`，会绕过保护。
2. **轮换 key** 优先用面板「凭证管理」Tab：改一次，自动重启所有引用它的网关；
   或命令行 `cred_upsert` 覆盖同名槽位。
3. 若某个 key 曾出现在聊天记录、截图或共享环境，**去对应平台重新生成**，再回填槽位。
4. `credentials.json` 采用 DPAPI，仅在当前用户+机器可解密；跨机器部署需逐机重新填 key。
5. 网关默认只监听 `127.0.0.1`，无对外认证。若要开放到 LAN，务必先配置 `security` 相关项，
   不要直接改 `listen.host` 为 `0.0.0.0`。
6. 本仓库为**私有**仓库。若将来改为公开，需再次全量扫描凭证与文档中的真实 key / 路径。

---

## 8. 验证清单（clone 后自检）

- [ ] `shared/env.local.bat` 已创建，用到的变量已填真实 key
- [ ] `shared/credentials.json` 已创建，主链路槽位已填 key（`python -c "import sys;sys.path.insert(0,'shared');import crypto_dpapi as c;print([x['id'] for x in c.cred_list()])"` 可列出槽位）
- [ ] 四个 `/healthz` + 面板 `/api/healthz` 均返回 200
- [ ] 面板「凭证管理」Tab 能看到各槽位及其 `used_by` 引用
- [ ] 实际发起一次 LLM / 图片 / 视频 / TTS 请求，确认上游鉴权通过

---

## 8. P4 面板安全加固（2026-11-23）

本仓库在 P4 阶段为控制面板增加了三层安全防护，**默认全部关闭、零副作用**。

### 8.1 配置项（config/enhanced-config.json）

```json
"security": {
  "_comment": "P4 面板安全加固。默认全部关闭；仅在面板暴露到局域网/反向代理时才开启。",
  "auth": {"enabled": false},      // 写端点鉴权
  "cors_allow_all": false,         // CORS 允许所有域名
  "reveal_plaintext": false        // reveal 返回明文 key
}
```

| 字段 | 默认值 | 说明 |
|------|--------|------|
| `auth.enabled` | `false` | true 时所有 POST 需带 `X-Panel-Token: <token>` 头，token 取环境变量 `EG_PANEL_TOKEN`；未设置则一律拒绝写 |
| `cors_allow_all` | `false` | true 时响应头返回 `Access-Control-Allow-Origin: *`（默认仅同源） |
| `reveal_plaintext` | `false` | true 时凭证显示完整明文；默认打码（前 4 后 4 中间星号） |

### 8.2 行为变更

| 变更项 | 改前 | 改后（默认） |
|--------|------|-------------|
| CORS 响应头 | 始终 `*` | 不发送（同源） |
| POST 鉴权 | 无 | 可选（通过 `auth.enabled`） |
| reveal 返回值 | 完整明文 key | 打码 `sk-a*******1234` + `"masked": true` |
| 凭证库损坏 | 静默空库 → 下次覆盖丢全部 key | 改名隔离 `.corrupt-<ts>` 保留现场 |
| .bak 备份内容 | 新配置（回滚无效） | 旧配置（可回滚） |

### 8.3 启用步骤

#### 场景：面板暴露到局域网或反向代理

1. 编辑 `config/enhanced-config.json`：
   ```json
   "security": {
     "auth": {"enabled": true},
     "cors_allow_all": false,
     "reveal_plaintext": false
   }
   ```

2. 启动面板时设置环境变量：
   ```bash
   # Windows (cmd)
   set EG_PANEL_TOKEN=your-strong-secret-token
   python control-panel/server.py

   # Linux/Mac
   export EG_PANEL_TOKEN=your-strong-secret-token
   python control-panel/server.py
   ```

3. 调用写接口时带上 Token：
   ```bash
   curl -X POST http://192.168.1.100:8897/api/manage \
     -H "Content-Type: application/json" \
     -H "X-Panel-Token: your-strong-secret-token" \
     -d '{"gw":"llm","action":"..."}'
   ```

4. 前端自动注入 Token（localStorage 持久化）：在「安全设置」Tab 填入 Token 后点击「应用 Token」。

### 8.4 安全检查端点

新增 `GET /api/security`，返回当前安全状态：

```json
{
  "ok": true,
  "auth_enabled": false,
  "cors_allow_all": false,
  "reveal_plaintext": false,
  "token_configured": false
}
```

前端「安全设置」Tab 会实时展示以上信息。

### 8.5 注意事项

- **Token 未配置但 auth.enabled=true**：所有写请求返回 403，面板无法操作 → 必须先设好 `EG_PANEL_TOKEN` 再开 auth。
- **reveal 打码 vs 明文**：默认打码更安全；如需调试可查看明文，临时开启 `reveal_plaintext=true`。
- **CORS `*` 风险**：开启 `cors_allow_all=true` 时必须同时开启 `auth.enabled=true`，否则任何网站都能调用你的写接口。
