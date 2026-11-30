# P11 · 视频网关「同步 + 异步」调用说明

> 适用：`POST http://127.0.0.1:8799/v1/videos`
> 日期：2026-11-26 ｜ 兼容：不带新字段的调用方行为完全不变

---

## 1. 一句话结论

视频任务天生要跑几分钟，所以网关提供**两条取结果的通道**，由 `delivery` 决定怎么组合：

| 通道 | 怎么用 | 适合 |
|---|---|---|
| 同步 | 请求里给 `max_sync_seconds`（或老参数 `wait`），网关扣着连接等到完成 | 短视频 / 队列空闲，想一次拿到结果 |
| 回调 | 请求里给 `sync_callback_url`，终态由网关主动 POST 过来 | 长视频 / 队列排队，不想占连接 |
| 轮询 | 不带回调，拿 `id` 自己 `GET /v1/videos/{id}` | 老用法，完全保留 |

`delivery` 只是决定「要不要现场等」，**回调与轮询始终可用**（给了回调地址就会推）。

---

## 2. 三种典型调用

### 2.1 纯异步 + 回调（推荐给长视频）

```bash
curl -s -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "雨夜的老巷，油纸伞下的人回头",
    "model": "agnes-video-2.5-flash",
    "seconds": "5",
    "size": "1280x720",
    "task_id": "shot-042-take1",
    "delivery": "async",
    "sync_callback_url": "http://127.0.0.1:8765/api/eg/video-callback",
    "sync_callback_token": "换成你自己的随机串"
  }'
```

返回 `202`（**提交受理后**才返回，见下方「提交阶段」说明）：

```json
{
  "id": "vt_9f3c1a2b4d5e6f70",
  "task_id": "shot-042-take1",
  "object": "video",
  "status": "queued",
  "model": "agnes-video-2.5-flash",
  "progress": 0,
  "poll_url": "/v1/videos/vt_9f3c1a2b4d5e6f70",
  "task_url": "/v1/tasks/shot-042-take1",
  "delivery": "async",
  "callback": {"mode": "once", "inline": false,
               "url": "http://127.0.0.1:8765/api/eg/video-callback"}
}
```

### 2.2 同步优先，超时转异步（一次调用两种兜底）

```bash
curl -s -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "雨夜的老巷，油纸伞下的人回头",
    "model": "agnes-video-2.5-flash",
    "seconds": "5",
    "task_id": "shot-042-take1",
    "delivery": "sync",
    "max_sync_seconds": 120,
    "sync_callback_url": "http://127.0.0.1:8765/api/eg/video-callback",
    "sync_callback_token": "换成你自己的随机串"
  }'
```

- 120 秒内出结果 → **200**，body 就是最终任务对象（带 `url` / `local_url` / `file`）
- 120 秒没出 → **202**，body 里 `status` 仍是 `queued`/`processing`，带 `Location`、`Retry-After`，之后等回调或自己轮询
- 上游报错 → **200**，`status:"failed"` + `error`（不要只看 HTTP 码）

### 2.3 老写法（纯异步 + 轮询）

```bash
curl -s -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{"prompt": "...", "model": "agnes-video-2.5-flash"}'

curl -s "http://127.0.0.1:8799/v1/videos/vt_xxx?wait=30"
```

不带 `delivery` / `wait` / 回调字段时，返回与改造前一致（`202` + 原始任务体），老调用方零感知。

### 2.4 ⚠️ 「提交阶段」与「出片阶段」是两件事

`delivery=async` 只表示**不等出片**，不代表 202 立刻回来。提交本身要等上游接单：

- 正常：几百毫秒～几秒
- 上游队列满（`503 video_queue_full`）：网关会按 `queue_full_retry`（默认 3 次）× `queue_full_wait_sec`（默认 30s）原地重试
- 单次提交 HTTP 超时 `submit_timeout_sec`（默认 240s），还可能换候选重试

**结论：调用方 POST 的 HTTP 超时必须给足**（建议 ≥300s，示例脚本用 `--post-timeout 300`）。
客户端提前断开**不会**取消网关侧提交（线程仍在跑），但调用方拿不到 `id`，结果只能靠回调——
如果连回调端点都已退出，这次就白跑了。所以「提交立刻返回」要等后续的后台提交改造（见第 8 节）。

---

## 3. 参数详解

### 3.1 投递控制字段（新增，全部可选）

| 字段 | 类型 | 默认 | 说明 |
|---|---|---|---|
| `task_id` | string ≤128 | 无 | **幂等键**。相同 `task_id` + 相同参数在 24h 内重复提交，网关直接返回既有任务，不重跑上游。建议 `镜头号-take-内容哈希` |
| `delivery` | `auto`\|`sync`\|`async` | `auto`（配置 `delivery_default`） | 投递模式，见 3.2 |
| `max_sync_seconds` | int | 无 | 同步等待预算。被 `sync_budget_cap_sec`（默认 300）夹住，硬上限 900 |
| `sync_callback_url` | http/https | 无 | 回调地址；给了就启用推送 |
| `sync_callback_token` | string | 无 | 回调鉴权，网关以 `Authorization: Bearer <token>` 发出；只存内存，不回显、不写日志 |
| `wait` | int | 无 | **老参数**，等效 `max_sync_seconds`（body 或 `?wait=` 都认）。`delivery=async` 时被忽略 |

> ⚠️ **不要用 `mode` 表达同步/异步**。视频的 `mode` 是**生成模式**（`text` / `keyframe` / `reference`）。
> 为了不炸老代码：如果 `mode` 传了 `auto`/`sync`/`async` 且没给 `delivery`，网关会**当投递模式处理**并从请求里摘掉，
> 但这只是兼容垫片——新代码请一律用 `delivery`。

### 3.2 `delivery` 三态判定表

| `delivery` | 给了预算（`max_sync_seconds`/`wait`） | 行为 |
|---|---|---|
| `auto`（默认） | 没给 | 立即 `202`（与改造前一致） |
| `auto` | 给了 | 等到预算用完：完成→`200`，超时→`202` |
| `sync` | 给了 | 同上，按给的预算 |
| `sync` | 没给 | 用配置 `sync_budget_sec`（默认 45s） |
| `async` | 给不给都一样 | 立即 `202`，**从不等待** |

### 3.3 业务字段（与改造前一致，未变）

| 字段 | 说明 |
|---|---|
| `prompt` | 必填，空则 `400` |
| `model` | 不传用默认模型；传了但不存在/停用直接 `400`（不静默换模型） |
| `seconds` | 时长，字符串或数字，按成员配置归一 |
| `size` / `aspect_ratio` | 分辨率与比例 |
| `mode` | 生成模式：`text` / `keyframe` / `reference`；别名（`i2v`、`t2v` 等）会归一 |
| `image` / `image_url` | 单图即 keyframe |
| `first_frame` / `last_frame` | 首尾帧 |
| `reference_images` | 多图参考即 reference |
| `negative_prompt` / `seed` / `watermark` / `audio` | 透传给支持的上游 |
| `strict_model` | 只要点名的模型，不 fallback |

---

## 4. 响应详解

### 4.1 `200` 同步完成

```json
{
  "id": "vt_9f3c1a2b4d5e6f70",
  "object": "video",
  "status": "completed",
  "model": "agnes-video-2.5-flash",
  "group": "agnes-video",
  "prompt": "...",
  "progress": 100,
  "url": "https://上游临时地址/v.mp4",
  "file": "vid-agnes-20261126-074500-a1b2c3.mp4",
  "local_path": "E:\\<USER>\\AI\\EnhancedGatewaysPlus\\video\\outputs\\vid-agnes-....mp4",
  "local_url": "http://127.0.0.1:8799/files/vid-agnes-....mp4",
  "error": null,
  "created_at": 1795650000,
  "completed_at": 1795650180
}
```

取文件优先用 `local_path`（**绝对路径**，同机可直接 `open()`），或 `local_url`。

### 4.2 `202` 已受理 / 同步超时

```json
{
  "id": "vt_9f3c1a2b4d5e6f70",
  "task_id": "shot-042-take1",
  "object": "video",
  "status": "queued",
  "model": "agnes-video-2.5-flash",
  "progress": 0,
  "poll_url": "/v1/videos/vt_9f3c1a2b4d5e6f70",
  "task_url": "/v1/tasks/shot-042-take1",
  "delivery": "sync",
  "eta_seconds": 120,
  "callback": {"mode": "once", "inline": false, "url": "..."}
}
```

Header：`Location: /v1/videos/<id>`、`Retry-After: <poll_interval_sec，默认 15>`

> 判断「到底完成没有」**永远看 `body.status`**，不要只看 HTTP 码。

### 4.3 幂等重放

| 既有任务状态 | 返回 |
|---|---|
| `queued` / `processing` | `202` + 同一 `id`，Header `X-EG-Idempotent-Replay: 1` |
| `completed` / `failed` | `200` + 最终任务体，Header `X-EG-Idempotent-Replay: 1` |

### 4.4 错误码

| HTTP | `error.type` | 含义 | 调用方动作 |
|---|---|---|---|
| 400 | `invalid_request_error` | 缺 `prompt`、模型不存在、回调地址非法 | 改请求，别重试 |
| 409 | `task_id_conflict` | 同一 `task_id` 换了参数 | 换 `task_id`，或先查既有任务 |
| 429 | `insufficient_quota` | 所有上游不可用 | 退避重试 |
| 503 | `upstream_queue_full` | 上游队列满（`retry_after_sec`） | 按 `retry_after_sec` 重试 |
| 503 | `upstream_cooling` | 全部在冷却 | 等 `retry_after_sec`，别换模型 |

---

## 5. 回调契约

### 5.1 请求（网关 → 调用方）

```http
POST <sync_callback_url>
Content-Type: application/json
Authorization: Bearer <sync_callback_token>
X-EG-Task-Id: shot-042-take1
X-EG-Callback-Attempt: 1
```

```json
{
  "object": "video.callback",
  "task_id": "shot-042-take1",
  "status": "succeeded",
  "model": "agnes-video-2.5-flash",
  "requested_model": "agnes-video-2.5-flash",
  "cost_sec": null,
  "created_at": 1795650000,
  "finished_at": 1795650180,
  "error": null,
  "gateway": {"group": "agnes-video", "model": "agnes-video-2.5-flash",
              "gateway_task_id": "vt_9f3c1a2b4d5e6f70"},
  "video": {
    "mime": "video/mp4",
    "file": "vid-agnes-20261126-074500-a1b2c3.mp4",
    "local_path": "E:\\...\\video\\outputs\\vid-agnes-....mp4",
    "local_url": "http://127.0.0.1:8799/files/vid-agnes-....mp4",
    "url": "https://上游临时地址/v.mp4",
    "bytes": 5242880,
    "sha256": "…"
  },
  "inline": false,
  "attempt": 1
}
```

- `status` 只有 `succeeded` / `failed` 两个终态
- 失败时 `error` 有值，`video` 里可能没有文件
- **默认不内嵌 base64**（`inline_video=false`）：视频几 MB～十几 MB，内嵌后 JSON 会到 20MB+，`urllib` 一次性 `json.loads` 有内存风险。要开：`video-config.json → async_callback.inline_video=true`（不推荐）
- 成功时 `video.url` 是**上游临时地址**（会过期），长期用 `local_path` / `local_url`

### 5.2 调用方回调端点必须做到

1. **按 `task_id` 幂等**：同一 `task_id` 收到多次，只落一次库
2. **立刻返 2xx**（先入库再异步处理）。网关推送超时 `push_timeout_sec`（默认 60s）
3. `token` 别写日志
4. 校验 `Authorization` 失败请返 401（网关会按退避重试，不会无限重推）

### 5.3 重试与放弃

非 2xx / 超时 → 按 `retry_seconds`（默认 `[1, 5, 15, 60]`）重试，共 4 次；
仍失败记 `gave_up`，停止推送。收到 2xx 立刻记 `pushed`，**永不重推**。

---

## 6. 兜底查询（回调丢了也能捞回来）

| 端点 | 说明 |
|---|---|
| `GET /v1/videos/{id}?wait=30` | 原生任务视图，`wait` 可阻塞 |
| `GET /v1/tasks/{task_id}` | 回调库视图：含 `push.state` / `push.attempts`，终态带 `result` |

两个都在 TTL 24h 内有效；`/v1/tasks/{task_id}` 里 `task_id` 是你传的那个（没传就是网关 `id`），**`task_id` 与网关 `id` 都能查**：

| 情况 | `GET /v1/tasks/{你传的 task_id}` 返回 |
|---|---|
| 任务还在跑 | `200` + `status:"processing"` + `task_id` 回显（靠提交时写的索引换算，内存里，重启后失效） |
| 已终态 | `200` + 回调库视图（`status` / `push.state` / `result`） |
| 既没索引也没记录 | `404` `任务不存在或已过期` |

> 注意：正在跑但**网关重启过**的任务，索引在内存里丢了 —— 这时只能用它返回过的网关 `id` 查，或者干脆重提（`task_id` 相同会重新走一遍上游）。


---

## 7. 调用方接入清单

- [ ] 每次提交带 `task_id`（同一镜头重试复用，换了输入就换 id）
- [ ] 长视频用 `delivery:"async"`；想赌一把就 `sync` + `max_sync_seconds:120`
- [ ] **POST 的 HTTP 超时 ≥ 300s**（提交阶段可能被上游排队拖长，断开不等于取消）
- [ ] 处理返回时**先看 `body.status`**，再看 HTTP 码
- [ ] `202` 之后：等回调 / 轮询（间隔参考 `Retry-After`）/ 先干别的
- [ ] 回调端点实现 `task_id` 幂等 + 立即 2xx
- [ ] 404 用 `GET /v1/tasks/{task_id}` 兜底，别直接判失败
- [ ] 失败重试只重试「可重试类」：`429` / `503` / 网络错；`400` / `409` 别重试

## 8. 已知边界

- **幂等索引在内存**：网关重启后 24h 窗口失效，同一 `task_id` 会重新提交（回调记录仍在磁盘，24h 内 `GET /v1/tasks` 可查）
- **提交阶段仍会阻塞**：`delivery=async` 只是不等出片，上游排队时提交可能要几十秒到几分钟。
  真正的「202 立刻返回 + 后台提交」还没做（需要把 `submit_video` 挪到后台 worker，
  并处理"占位任务 → 真实任务"的 id 映射）；当前请把调用方 POST 超时设到 300s 以上
- 同步等待期间进程重启 → 该次请求断掉，但任务/回调仍在（视频任务本身在内存，重启会丢正在跑的）
- 回调只有一次终态推送；`gave_up` 之后只能靠 `GET /v1/tasks`
- 控制面板暂未渲染视频异步任务列表，只有 `/status` 与 `/v1/tasks`

---

## 9. 实现位置（便于排障）

| 位置 | 作用 |
|---|---|
| `video/video-gateway.py::_eg_video_submit` | 投递三态判定、幂等重放、202/200 分支 |
| `video/video-gateway.py::_delivery_view` | 202 响应补 `poll_url` / `task_url` / `callback` |
| `video/video-gateway.py::_client_get/_client_remember` | `task_id` 幂等索引（TTL 24h，上限 5000） |
| `video/video-gateway.py::_async_video_hook` | 终态落库 + 推送（含 `video.url` / `local_url`） |
| `shared/async_push.py::parse_request(video=True)` | 读 `delivery`，`mode` 留给生成模式 |
| 配置 `video/video-config.json` | `delivery_default` / `idempotency_ttl_hours` / `async_callback.*` |
| 自测 `tools/selftest_p11_video_delivery.py` | 29 项，覆盖三态 / 幂等 / 回调字段 |
