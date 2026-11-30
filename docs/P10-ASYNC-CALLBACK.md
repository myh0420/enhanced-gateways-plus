# P10 · 异步出图 + 主动回调推送（2026-11-25）

> 一句话：**调用方等不了那么久，就让网关出完图主动送过去。**
> 本次只做图片；视频侧只留出口（收字段、挂完成钩子、默认关闭），调用方继续走轮询。
>
> **2026-11-26 更新**：视频侧已启用（`async_callback.enabled=true`），并补了投递三态、
> 超时 202、提交幂等、回调 URL 字段 —— 见 `docs/P11-VIDEO-SYNC-ASYNC.md`。

## 1. 为什么要这个

| 环节 | 改动前的值 |
|---|---|
| `image-config.json::request_timeout_sec` | **660s** |
| 调用方 `provider_gen.py` 调 8798 | `timeout=180` |
| 网关线程模型 | `ThreadingHTTPServer`，**对端断开不会中断工作线程** |

现象：图在 180s 后才出来，调用方已经超时断连；图照样落盘到 `outputs/images/`，
只是**送不回去**——白烧一次上游额度。

## 2. 契约（调用方按这个对接）

### 2.1 请求：`POST /v1/images/generations`

在原有 OpenAI 字段之外，**可选**增加 5 个字段。**一个都不带时，行为与改动前逐字节一致。**

| 字段 | 类型 | 说明 |
|---|---|---|
| `task_id` | string | 幂等键，建议用镜头/资产哈希。不给则网关生成 `img_<16hex>` |
| `sync_callback_url` | string | http/https。**有值才启用回调** |
| `sync_callback_token` | string | 回调鉴权，网关以 `Authorization: Bearer <token>` 发出；只放 header，不进 body、不写日志 |
| `mode` | string | `auto`（默认）/ `sync` / `async` |
| `max_sync_seconds` | int | 可选，本次允许的同步窗口；会被 `sync_budget_cap_sec` 夹住 |

判定顺序：

1. 没有 `sync_callback_url` → 恒同步（老行为）
2. `mode=sync` → 同步
3. `mode=async` → 直接 202
4. `mode=auto` → 估时 ≤ 预算 → 同步 200；否则 202

估时 = 该模型近期成功调用的 `cost_sec` p50 × 1.3（样本 <1 时回落全局 p50，再回落
`bootstrap_estimate_sec`）。样本来自每次**真实上游调用**（缓存命中不计，否则会把估时拉低）。

### 2.2 同步：`200`

与改动前完全一致（`data[].url` / `saved[].local_path` / `_gateway`）。

### 2.3 异步：`202`

```json
{
  "id": "shot-042", "task_id": "shot-042", "object": "image.task",
  "status": "queued", "model": "agnes-image-2.5-flash",
  "eta_seconds": 90,
  "push": {"state": "pending", "attempts": 0, "pushed_at": null},
  "poll_url": "/v1/tasks/shot-042",
  "callback": {"mode": "once", "inline": true}
}
```

### 2.4 回调：网关 `POST` 到 `sync_callback_url`

```json
{
  "object": "image.callback",
  "task_id": "shot-042",
  "status": "succeeded",          // succeeded | failed
  "attempt": 1,
  "model": "agnes-image-2.5-flash",
  "cost_sec": 21.71,
  "inline": true,
  "total_bytes": 1610973,
  "images": [
    {"index": 0, "mime": "image/png", "bytes": 1610973,
     "sha256": "4942bbd3…", "b64": "iVBORw0K…", "local_path": "…png"}
  ],
  "image_b64": "iVBORw0K…",       // 仅 n=1 时额外给一份，等同 images[0].b64
  "saved": [{"file": "…png", "local_path": "…png", "bytes": 1610973}],
  "size": "1024x1024", "error": null,
  "created_at": 1795536521, "finished_at": 1795536543,
  "gateway": {"via": "agnes-image::agnes-image-2.5-flash::main", "group": "agnes-image"}
}
```

**成功和失败都推**——调用方靠这条消息决定下一步，不能只在成功时推。

**为什么内嵌 base64 而不是给 URL**：网关的 `outputs/` 目录生命周期归网关管，
调用方不该依赖它；base64 一次到位，落不落盘由调用方决定。
（`max_inline_bytes > 0` 且总体积超限时，`b64` 会被剥掉、`inline=false`，
此时只能靠 `local_path`——本机同盘场景可用；默认 0 = 不限制。）

### 2.5 幂等 / 重试 / 兜底

| 场景 | 网关行为 |
|---|---|
| 同 `task_id` 再提交，参数相同且已完成 | **200** 直接返回上次结果，不重跑、不重推 |
| 同 `task_id` 再提交，正在跑 | **202** 同一个 task，不新起 worker |
| 同 `task_id` 但请求参数不同 | **409** |
| 回调返回非 2xx / 连不上 | 按 `retry_seconds`（默认 1/5/15/60s）重试 4 次，然后 `gave_up` |
| 回调返回 2xx | 记 `pushed`，**永不再推** |
| 回调丢了 / 调用方重启 | `GET /v1/tasks/<task_id>` 取同一份结果（保留 `poll_ttl_hours`=24h，重启后仍可读） |

`GET /v1/tasks/<id>` 支持 `?wait=<秒>`（上限 900）阻塞等待，方便沿用同步语义过渡。

## 3. 网关侧实现

| 文件 | 改动 |
|---|---|
| `shared/async_push.py` | **新增**。任务存储（原子写、TTL）、耗时簿、同步/异步判定、回调 body 组装、带退避的单线程推送器、重启补推 |
| `image/image-gateway.py` | 路由分叉 + `_async_image_worker`（复用同一个 `pipe.run`，只是不写 HTTP 响应）+ `GET /v1/tasks/*` + `GET /admin/async-tasks`；同步成功时记耗时样本；`/admin/settings` 热更新后重建 cfg |
| `video/video-gateway.py` | **只留出口**：`POST /v1/videos` 收 3 个字段存到 task，终态（completed / failed / 超时）调 `_async_video_hook`；`GET /v1/tasks/*` 先查回调库再回落原生任务。默认 `enabled=false` → 不落库、不推送 |
| `image/image-config.json` / `video/video-config.json` | 新增 `async_callback` 段 |
| `tools/selftest_p10_async_callback.py` | 新增，54 项 |
| `docs/P10-ASYNC-CALLBACK.md` | 本文 |

状态落盘：`enh_state/async-tasks/{image,video}/<task_id>.json`；耗时样本：`enh_state/async-latency-image.json`。
**记录里不存 base64**，推送/查询时按 `local_path` 现读 —— 否则磁盘会被几十 MB 的图撑爆。

### 配置项

```json
"async_callback": {
  "enabled": true,                    // 图片：开；视频：false（只留出口）
  "sync_budget_sec": 45,             // 同步窗口预算
  "sync_budget_cap_sec": 300,        // max_sync_seconds 的上限
  "bootstrap_estimate_sec": 90,      // 冷启动估时（无样本时）
  "retry_seconds": [1, 5, 15, 60],
  "push_timeout_sec": 30,            // 视频侧给 60
  "max_inline_bytes": 0,             // 0 = 一律内嵌
  "poll_ttl_hours": 24,
  "allow_private_callback": true     // 本机场景；设 false 则拒内网/回环地址（防 SSRF）
}
```

## 4. 调用方对接清单

1. 出图前 `task_id = "shot-%s" % 镜头id`（稳定、可重放）
2. POST 时带 `sync_callback_url` + `sync_callback_token`，`mode=auto`（或直接 `async`）
3. 收到 200 → 走原来那套
4. 收到 202 → 记下 `task_id` 后**立刻释放连接**，不要再等
5. 回调端点：
   - 校验 `Authorization: Bearer <token>`
   - 用 `task_id` 做幂等（重复到达只处理一次）
   - `status=succeeded` → `base64.b64decode(image_b64)` 落盘；`failed` → 按 `error` 重试
   - **必须尽快返回 2xx**（处理逻辑放后台），否则会被当成失败重推
6. 兜底：启动时/超时未收到回调，用 `GET /v1/tasks/<id>` 补一次
7. 老代码不用改：不带字段，行为不变

## 5. 自测与联调

```bash
python tools/selftest_p10_async_callback.py     # 54/54
```

覆盖：字段解析/剥离、预算夹逼、估时、耗时簿持久化、任务存储原子写与 TTL、
base64/sha256/内嵌上限、退避重试到 `gave_up`、`pushed` 不重推、重启补推、
同步路径不变、202 即时性、回调 token 头、同 task_id 幂等重放与 409、
`GET /v1/tasks` 兜底、回调字段不透传 `handle_image`、视频出口开/关两态。

真实链路联调（临时端口 8898 起新实例，不碰线上 8798）实测：

```
POST -> HTTP 202 (0.03s)
[2s] running  → [22s] succeeded, push=pushed
回调 1 次: status=succeeded, bytes=1610973, b64_len=2147964,
          Authorization: Bearer live-token, X-EG-Task-Id: live-t1
```

## 6. 已知边界

- ~~**视频侧上游"失败"状态不会落成 failed**~~ —— **2026-11-25 已修**：新增
  `_poll_apply()` 包住 `_poll_once()`，把 `(done, error)` 里的失败真正写回任务
  （并触发一次终态出口），`poll_worker` 与 `_wait_task` 两处调用点都换成它；
  已被别处收尾（completed/cancelled）的任务不会被覆盖。改造前该失败要等
  `task_max_wait_sec`（默认 900s）超时才落盘，调用方白等十几分钟。
- 视频若要内嵌 base64，需把 `async_callback.inline_video` 置 true —— **默认 false**，
  因为单条 12s 720P 视频几 MB～十几 MB，调用方 `urllib` 一次性 `json.loads` 有内存风险。
- 网关进程重启后，**正在出图的异步任务会丢**（worker 是内存线程）；已完成未推的会补推。
  图片可重放（同 `task_id` 重新提交即可），视频不行（任务本身就在内存里）。
- 控制面板暂未渲染异步任务列表，只有 `GET /admin/async-tasks` 这个 JSON 口。

## 7. 生效方式

改的是网关 `.py`，**需要重启对应网关进程**：

- 图片：关掉 8798 的窗口再双击 `image/start-image.bat`（有正在出的图会中断，建议空闲时做）
- 视频：下次启动时自然生效；视频任务在内存里，别在跑任务时重启

**当前状态（2026-11-25 00:24）**：8798 与 8799 均已在跑新代码（`/healthz` 可见
`/v1/tasks/*`、`/admin/async-tasks` 路由）。8799 那次重启是为了带上 `_poll_apply()`
（上游失败即时落 failed），重启前 `tasks_total=0`，无任务中断。

回滚：`_backup_p10/` 里有改动前的 `image-gateway.py` / `video-gateway.py` / 两份 config。
