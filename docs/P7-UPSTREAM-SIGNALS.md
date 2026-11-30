# P7：把上游「已经明说的信号」全部用上

本阶段解决三件事：**看得见用哪把 Key**、**上游说模型下线/要等 30 分钟就别再撞**、**面板能单模型测通不通**。
全部改动只在 EnhancedGatewaysPlus 内，原项目未动；备份在 `_backup_p6/`（P7 复用同一批备份基线）。

---

## 一、Key 可见（调用记录）

### 现象
调用记录里只显示 `POST host/path` + `HTTP xxx`，看不到这一枪打的是哪把 Key；
进行中的任务更是完全没有 Key 信息，只能等结束看 `served_by` / `tried_keys`。

### 原因
面板渲染层其实早就支持 `step.key`，缺的是**写入端**：
`trace_call()` 记录 `POST …` 这一步时只带了 URL，Key 在 `headers` 里，没被提取出来。

### 改动
- `shared/activity.py`
  - `trace_call(act, url, method, note, key=None)` / `ActivityLog.trace(..., key=)`
  - `_Trace` 把 `key` 同时写进 `attempt` 步和 `done` 步；未传时不写空字段
- `llm/free_llm_gateway.py`
  - `http_post_json(..., mk=None)` / `post_chat(..., mk=None)`，透传给 trace
  - 所有出站点补上 `mk`：精确匹配、fallback 链、同组兄弟 key 重试、并发探测、retry-after 重试、自动同步探测
- `shared/gw_core.py`
  - `http_post_json / http_get_json / http_get_binary` 增加可选 `mk=`（图片/视频网关后续可直接复用）
- `control-panel/index.html`
  - 进行中的记录回落到「最近一步的 key」，显示 `🔑 当前尝试 Key`

### 展示口径
`mk` 形如 `组::模型::keyID`（单 Key 组为 `组::模型`）。**只含槽位标识，不含明文密钥**。

---

## 二、上游说「模型没了」就真的别再调

### 现象
```
POST integrate.api.nvidia.com/v1/chat/completions
HTTP 410 — {"title":"Gone","detail":"The model 'deepseek-ai/deepseek-v4.1-flash'
has reached its end of life on 2026-11-16T08:00:00Z and is no longer available."}
```
下一次请求还是照打，因为 410 落进了「其它 4xx」分支，只按普通 5xx 冷却 30 秒。

### 改动
- 新增 `is_model_gone(status, body)`：`410/451`，或 body 命中
  `end of life / no longer available / decommission / has been retired / no longer supported / sunset …`
- 三个出站路径（精确匹配、fallback、流式）都加了 `model-gone` 分支：
  - 冷却 `86400 * 30`（30 天）
  - `mark_dead()` 写进死亡名单，供自动同步剔除
- `_classify_probe()` 把 410/EOL 归到 `GONE`（面板测试按钮不再显示成「网络问题」）

### 顺带修掉的两个真 bug

**① 死亡名单的键从来没对上过**
`mark_dead(mk)` 写的是 `组::模型::keyID`，而自动同步剔除时查的是 `组::模型` ——
两者永不相等，所以**死模型其实一次都没被剔除过**。
现在 `mark_dead()` 统一归一到两级键（`model_dead_key()`）。

**② 死亡名单路径会随工作目录漂移**
配置里写的是相对路径 `dead-models.json`，从项目根启动会读写根目录那份、从 `llm\` 启动才读写 `llm\` 那份。
现在锚定到网关目录（`BASE_DIR`），只剩一个有效文件。

**③ 死模型在剔除生效前仍会被路由**
`build_candidates()` 与 `/v1/models` 都加了过滤：已在死亡名单里的 `组::模型` 不进候选、不对外暴露。

> 已把这次真实观测回填：`nvidia-direct::deepseek-ai/deepseek-v4.1-flash → model-gone HTTP410`。

---

## 三、429 里写的「等 1800 秒」要当真

### 现象
```
POST api.unorouter.com/v1/chat/completions
HTTP 429 — "The free tier allows 1 request(s) every 30 min per account on
voyage-multilingual-2:free … retry in 1800s"
```
以前的解析只认 `retry after 42s` / `try again in 30s`，`retry in 1800s` 匹配不上，
于是只按默认 60s 冷却 → 窗口期内反复撞。

### 改动
`shared/gw_core.py::get_retry_after()` 现在支持：
| 文案 | 解析结果 |
|---|---|
| `retry in 1800s` | 1800 |
| `retry in 30 min` / `2 hours` | 1800 / 7200 |
| `every 30 min`（无 retry 字样） | 1800 |
| `请 30 秒后重试` / `每 30 分钟调用一次` | 30 / 1800 |
| `Retry-After` 头 | 优先，大小写不敏感 |
| 离谱数值 | 夹到 `[1, 86400]` |

另外，**精确匹配（用户指定模型）路径**原来只看 HTTP 头，现在与 fallback 链同口径，
也读 body 里的等待时长。

### 新增：组级饱和跳过（同一请求内）
UnoRouter 单凭证、176 个成员。旧逻辑只冷却「当前成员」，于是同一次请求会继续试
该组其它 175 个模型，每个都撞同一堵墙 —— 实测一次请求 **30 次尝试 / 180 秒**。

现在：429 给出的等待 ≥ `saturation_retry_after_sec`（默认 300）且**组内只有一把凭证**时，
把该组标记为「本次请求已饱和」，后续成员直接跳过（`attempts_log` 记 `group-saturated`）。
多凭证组不升级（多账号，兄弟 Key 可能还有额度）。

---

## 四、读超时（HTTP 0）单独冷却

`The read operation timed out` 与 5xx 混用 30 秒冷却，结果是：一个挂住的上游
30 秒后又被选中，再等满 30~45 秒才失败，一次请求连撞几个就是几分钟。

现在 `cooldown_seconds.timeout`（默认 120s）单独控制读超时/打开失败，
5xx 仍走 `server_error`（30s）。

---

## 五、面板：单模型「测试」按钮

模型管理里每个模型多一个 **测试** 按钮和一个结果徽标：
- 通畅：`✓ 1234ms`（绿色）
- 失败：`✗ 超时无响应 · 45012ms`（红色），悬停看上游原文与所用 Key
- 类型：`FREE / TIMEOUT / NOACCESS / PAID / UNSUPPORTED / GONE / RATELIMIT / QUOTA / ERROR`

### 链路
```
面板 index.html  →  POST /api/model-test        （control-panel/server.py，薄代理）
                 →  POST /admin/probe-model     （llm/free_llm_gateway.py）
                 →  _probe_member_detail(...)   （max_tokens=1 的极小请求）
```
- 探测逻辑只在网关进程里实现一次（凭证解析/DPAPI/超时都在那边），面板不重复实现
- **零副作用**：不 fallback、不进冷却、不改配置、不写死亡名单
- 网关未运行时返回明确提示；网关还在跑旧代码（无该端点）时提示「重启 LLM 网关」

### 顺带修掉：免密钥组探不通
`_first_credential_key()` 原来 `if val:` 会把「凭证存在但值为空串」的免密钥组（如 pollinations 的 anon）
判成「没有凭证」，导致探测直接返回 `NOKEY`。现在区分：
- `None` = 真的没有凭证（跳过）
- `""` = 有凭证槽位但匿名（照常发请求，不带 Authorization）

---

## 六、为什么「好多超时」——诊断口径

日志里 HTTP 0 + `The read operation timed out` 的含义很具体：**TCP 连上了、请求发出去了，但上游没在超时窗口内回内容**。
不是「域名解析不了」，也不是「模型不存在」（那是 404/410）。

三个证据：
1. 超时值精确等于配置：`agnes.request_timeout_sec=30` → 34.1s；`amd=45` → 45.3s；`nvidia` 走全局 45 → 45.7s
2. 同一次请求里，同一个 NVIDIA 端点下一次**1.1 秒就回了 410** —— 网络通、鉴权也在，是那个模型自己没了
3. 一次请求最终报 `REQUEST DEADLINE exceeded (180s, 30 attempts)` —— 大部分时间花在「每个成员等满 30~45 秒」

两种成因要分开看：
| 成因 | 特征 | 延长超时有用吗 |
|---|---|---|
| 上游把整段生成完才回包（非流式 + 长输出） | 输入长、`max_tokens` 大；小请求很快 | **有用** |
| 上游排队/限流后静默挂住 | 小请求也超时；同端点偶发 1s 完成 | 没用，只是多等 |

### 可调参数
| 参数 | 位置 | 现值 | 说明 |
|---|---|---|---|
| `request_timeout_sec` | 顶层 | 45 | 默认单次尝试超时 |
| `request_timeout_sec` | 组内 | agnes 30 / amd 45 | 组级覆盖 |
| `max_request_sec` | 顶层 | 180 | 单请求总时限（到点放弃） |
| `stream_timeout_sec` | 顶层 | 25 | 流式首包超时 |
| `cooldown_seconds.timeout` | 顶层 | 120 | 读超时后的冷却 |
| `saturation_retry_after_sec` | 顶层 | 300 | 多久算「这组本次饱和」 |

**长文本任务建议用 `stream: true`**：首字节很快回来，就不会被「等整段生成完」拖成读超时；
网关已经支持 SSE 透传（`stream_timeout_sec=25` 只管首包）。

---

## 七、自测

```bat
python tools\selftest_p7_upstream_signals.py    :: 35 项
python tools\selftest_p6_output_budget.py       :: 33 项（回归）
```
P7 覆盖：Retry-After 文案（含 UnoRouter 原文）、410/EOL 判定、死亡键归一、
410 接线（继续试下一个成员 + 落盘）、429 文案接线（两条路径）、组级饱和（单/多凭证）、
读超时冷却、死亡模型不进候选/不出现在 `/v1/models`、Key 追踪。

面板侧：`node --check` 通过；`/api/model-test` 在网关旧代码下返回友好错误（不崩）。

---

## 八、生效方式

`llm` / `control-panel` 都改了代码，需要重启：
1. 双击 `llm\start-llm.bat`（会带新端点与新判定）
2. 重启 `control-panel`（或在用 `start-panel.bat` 的窗口 Ctrl+C 后重开）
3. 刷新浏览器页面，模型管理里就能看到「测试」按钮

已确认的预期变化：
- 调用记录每条 `POST …` 后面出现 `🔑 组::模型::keyID`
- `nvidia-direct` 的 `deepseek-v4.1-flash` 不再被调用（死亡名单 + 候选过滤）
- UnoRouter 撞到 `retry in 1800s` 后，本次请求不再继续试该组其它模型
- 读超时的成员 120 秒内不再被选中
