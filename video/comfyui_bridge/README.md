# 把 ComfyUI（Wan2.1-VACE 本地视频）接进视频网关 8799

> 2026-11-06。所有文件都在本目录新建，**不改网关任何原有源码**。
> 前提：ComfyUI 0.33.0 已在 8188 运行，`ComfyUI-WanVideoWrapper` / `ComfyUI-GGUF` 已装，
> 参考图网格 `E:/<用户名>/comfyui/input/ref_grid.png` 已由 `批量生成分镜视频.bat` 生成。

---

## 一、结论：光改配置接不进去，必须加一层适配

视频网关（`video-gateway.py`）对**所有上游一视同仁**，没有 `kind` 概念，协议写死成：

| 步骤 | 网关行为 | 代码位置 |
|---|---|---|
| 提交 | `POST {base_url}{endpoint}`，body 是归一化后的 OpenAI 风格参数 | `submit_video` L355 |
| 取 id | 从响应挖 `video_id` / `id` / `task_id` | L387 |
| 轮询 | `GET {poll.url}`（`{id}` 占位），用 `dig_path(result, url_path)` 挖结果 URL | `_poll_once` L578 |
| 落盘 | `urllib.request.urlopen(url)` 下载成 `.mp4` | `_finish_video` → `gw_core.download_to_file` |

而 ComfyUI 是另一套：

```
POST /prompt     提交 **API 格式**工作流（不是 UI 格式） -> prompt_id
GET  /history/{id}  查状态 / 拿 SaveImage 输出的帧文件名
（帧是散装 PNG，需要自己合成 mp4）
```

**两者字段、生命周期、返回物全不对齐**。好在网关把轮询协议做成了可配置的 `poll` 段
（说明书原话："新增上游不用改代码"），所以只要本地跑一个薄适配服务把 ComfyUI 伪装成
「提交给 id → 轮询给 mp4 URL」的上游，配置里加一个组即可。

```
客户端 -> 8799 视频网关 -> 8199 适配服务 -> 8188 ComfyUI
                    <- video_result[0].url <- /files/xxx.mp4
```

---

## 二、配置怎么写（完整片段见 `ADD-to-video-config.json`）

```jsonc
{
  "name": "local-comfyui-wan",
  "shared_daily_limit": 0,               // 本地无日限额
  "base_url": "http://127.0.0.1:8199/v1",
  "endpoint": "/videos/generations",     // 网关会 POST 到这里
  "credentials": [
    { "id": "local", "value": "", "order": 0, "fallback_to_next_model": false }
  ],
  "poll": {
    "mode": "path",
    "url": "http://127.0.0.1:8199/v1/async-result/{id}",
    "status_path": "task_status",
    "done_values": ["SUCCESS"],
    "fail_values": ["FAIL"],
    "url_path": "video_result[0].url"    // dig_path 支持 a.b[0].c
  },
  "members": [
    {
      "model": "wan2.1-vace-local",
      "order": 0,                         // 比 agnes(10)/novai(20) 小 -> 本地当主力
      "request_overrides": { "drop": ["mode", "size"] }
    }
  ],
  "enabled": true
}
```

**逐字段为什么这么填：**

| 字段 | 依据 |
|---|---|
| `value: ""` | `gw_core.build_credential_list` 明确允许空串＝免密钥；网关 `if m.get("_key")` 为假就不发 `Authorization`。**别写 `env:XXX`**，环境变量不存在时该凭证会被丢弃，整组因「无可用凭证」被跳过 |
| `order: 0` | `build_candidates` 按 `int(m.get("order", 99))` 升序；现有 agnes=10、novai=20（后两组当前 disabled） |
| `enabled: true` | 组级 `enabled is False` 直接跳过（zhipu/novai 现在就是 false） |
| `drop: ["mode","size"]` | `apply_request_overrides` 会清掉下划线内部字段（含 `_size_pixel`）；保留 `seconds` / `aspect_ratio` / `negative_prompt` / `seed` / `image` 给适配器换算帧数与画面比例 |
| `model` 名 | **别叫 `cogvideox-flash`**（与其它组撞名）。也建议显式在请求里传这个 model，别依赖 `default_model`（当前是 `cogvideox-flash`） |
| `poll.mode: path` | 适配器把 task id 放在 URL 路径里；Agnes 那种 `query` 模式不适用 |
| `task_max_wait_sec` | 原值 **900 秒**，`poll_worker` 超过就判失败。6GB 跑 29-49 帧常要 5-20 分钟 → 建议改 **3600**（`merge_config.py` 的 `global_patch` 会顺带改） |

---

## 三、启用步骤（4 步）

1. **启动适配服务**：双击 `start-adapter.bat`（用 ComfyUI 的 venv python，含 cv2/PIL），窗口保持开着。
   验证：`curl --noproxy '*' http://127.0.0.1:8199/healthz` → `comfyui_8188: ok`。
2. **合并配置**（会先备份原文件）：
   ```bat
   cd /d E:\<用户名>\AI\Enhanced Gateways\video\comfyui_bridge
   python merge_config.py            :: 先 dry-run 看改动
   python merge_config.py --apply    :: 备份 + 追加组 + 调大超时
   ```
   只加组不动全局就加 `--no-global`。
3. **重启视频网关**：必须双击 `启动视频网关_含本地组.bat`（**不要用 `scripts\启动所有网关.bat`**，后者没设 `NO_PROXY`）。
4. **发一个任务**：
   ```bat
   curl --noproxy '*' -X POST http://127.0.0.1:8799/v1/videos ^
     -H "Content-Type: application/json" ^
     -d "{\"model\":\"wan2.1-vace-local\",\"prompt\":\"a man in ancient robes stands in mist, subtle motion\",\"seconds\":5}"
   ```
   返回 202 + task id，用 `GET /v1/videos/<id>?wait=60` 查进度，成品落在
   `E:/<用户名>/AI/Enhanced Gateways/video/outputs/videos/`。

---

## 四、注意事项（按翻车概率排序）

### P0

1. **`NO_PROXY` 是硬要求。** 本机实测 `HTTP_PROXY=http://127.0.0.1:64039` 且**没有** `no_proxy`，
   不带 `--noproxy` 访问 `127.0.0.1` 会直接 `upstream connect failed / 目标计算机积极拒绝`。
   网关三个地方都走 `urllib.request.urlopen`（提交、轮询、下载 mp4），全会被代理抢走。
   要么用本目录的启动 bat 设 `NO_PROXY=127.0.0.1,localhost,::1`，要么把这两行加进
   `shared/env.local.bat`（要改原文件，二选一即可，别两边都不做）。

2. **ComfyUI 必须先起、且 8188 常驻。** 适配服务只是转发，不会替你启动 ComfyUI。
   顺带提醒：`gateways/start-comfyui.bat` 带了 `--fp8_e4m3fn-text-enc`，
   而 GTX 1060 是 Pascal（SM 6.1）**没有 fp8 硬件**；我们的 T5 是 scaled_fp8、
   由 ComfyUI 原生 `CLIPLoader` 自行处理，建议把该参数去掉，改用
   `--lowvram --reserve-vram 1` 即可。

3. **`/prompt` 只认 API 格式，不认 UI 格式。** `multi_ref_video_workflow.json` 是
   UI 格式（nodes 数组 + links），**不能直接 POST**。适配服务里已内置手写的 API 格式
   （节点 id 字符串 → `{class_type, inputs}`，连线写成 `["7", 0]`），
   输入名已通过 `GET /object_info/<node>` 在 ComfyUI 0.33.0 上逐个核对过。

4. **别指望真 720P/1080P。** 6GB 显存下适配器把所有请求钳到 `832×480`（或 9:16 的
   `480×832`、1:1 的 `640×640`），`seconds` 钳到 **29-49 帧**（`(frames-1)%4==0`）。
   这是模型/硬件边界，不是配置错误。想提分辨率先解决显存。

### P1

5. **一次只能跑一个任务。** 适配器内置 `Semaphore(1)` 串行锁，网关并发派单会排队；
   排队超过 3500s 判失败。别手动绕过去并发提交，6GB 必 OOM。
6. **`task_max_wait_sec` 不调大会误判超时**（原 900s）。改完必须重启网关，配置不热加载。
7. **T5 走桥接，别换回 `LoadWanVideoT5TextEncoder`**：现有
   `umt5_xxl_fp8_e4m3fn_scaled.safetensors` 含 `scaled_fp8`，Wrapper 的加载器会直接抛
   `Invalid T5 text encoder model`。工作流里用的是 `CLIPLoader(type=wan)` →
   `CLIPTextEncode` → `WanVideoTextEmbedBridge`，零下载可用。
8. **参考图默认用 `input/ref_grid.png`**（离线拼好的 N 张 16:9 网格）。
   请求里带 `image`（base64 / dataURL / 本地路径）会改用单张。
   想换多参考图，重跑 `E:/<用户名>/comfyui/批量生成分镜视频.bat` 覆盖 grid 即可，无需改网关。
9. **端口别冲突**：8199 适配服务、8188 ComfyUI、8799 网关。三者都要在监听态。
   适配服务挂了，该组提交会失败并按 `server_error` 冷却 30s，不影响云端组。

### P2

10. **成品会存两份**：ComfyUI `output/` 里的帧 PNG + 适配服务 `outputs/` 里的 mp4 +
    网关 `outputs/videos/` 里的下载副本。E 盘只剩 27G，记得定期清帧。
11. **GGUF 不支持 `WanVideoVRAMManagement`**（源码会抛错），要省显存用 block swap。
12. 组名别叫 `novai-video`：`submit_video` 里对该组名有每日 5 次额度的特判。

---

## 五、排错速查

| 现象 | 查哪里 |
|---|---|
| `没有可用的上游组或凭证` | `value` 写成了 `env:XXX`？组 `enabled:false`？ |
| 提交后 `network_error` / 连接被拒 | P0-1 代理；`curl --noproxy '*' http://127.0.0.1:8199/healthz` |
| 提交 200 但任务 15 分钟后失败 | `task_max_wait_sec` 还是 900 |
| `工作流节点错误: {...}` | 适配服务日志 `adapter.log`；多半是 ComfyUI 未装 Wrapper/GGUF 或模型名对不上 |
| 轮询一直 PROCESSING | 看 ComfyUI 窗口的采样日志；6GB 慢是正常的 |
| `download failed` | 多半又是代理；网关下载 `http://127.0.0.1:8199/files/...` 被抢走 |
| 出来的视频很短 / 分辨率小 | P0-4 的钳制，预期行为 |

---

## 六、验证边界

已做：网关源码逐行核对（提交/轮询/下载/凭证/排序/超时）、
ComfyUI `GET /object_info` 反查 9 个节点的真实输入名与模型下拉列表、
`system_stats` 确认 0.33.0 + GTX 1060 6GB、代理实测、配置片段与合并脚本 dry-run。

**未做**：端到端跑一次 8799 → 8199 → 8188 的完整采样出片
（当前视频网关 8799 未运行，且一次 Wan 采样耗时较长）。
首次实跑请同时盯着三个窗口的日志，把报错发我即可定位。
