# 本机专属配置备忘（不在仓库里）

写于 2026-12-07。这个部署目录（`E:\mayuh\AI\EnhancedGatewaysPlus`）没有 git，所有运行中的生效配置都在这里；仓库副本在 `E:\mayuh\AI\EnhancedGatewaysPlus-github`。

**为什么要有这份文件**：仓库里的 `llm/gateway-config.json` 保持的是"未止血"状态。如果你哪天用仓库内容覆盖了这个部署目录（重新 clone、`git checkout -- .`、整目录复制），几个关键字段会被退回旧值，网关会重新变成"一个请求挂住 90 秒以上"和"组超时 30 秒才换下一个"的样子，而且不会有任何报错提示。这份文件就是那份对照清单。

已确认：核心代码（`llm/free_llm_gateway.py`、`image/image-gateway.py`、`video/*.py`、`control-panel/server.py`、`control-panel/index.html`）两个目录是**完全一致**的，仓库最新提交 `64ef0ca` 就是部署目录的现状。**唯一有实质差异的是配置文件。**

---

## 一、必须手工恢复的四处（`llm/gateway-config.json`）

| 字段 | 部署目录（正确） | 仓库（旧值） | 覆盖后的后果 |
|---|---|---|---|
| `max_request_sec` | `90` | **整个字段不存在** | 单个请求没有总时限，上游卡住时连接会被一直占着，直到客户端自己超时 |
| `cooldown_seconds.timeout` | `600` | `120` | 超时的成员 2 分钟就回到候选池，反复撞同一个挂掉的模型 |
| `groups[].internai.request_timeout_sec` | `12` | 未设置（走全局 45） | internai 单个请求要等 45 秒 |
| `groups[].requesty / kilo / ovhcloud.request_timeout_sec` | 均 `12` | 未设置 / `25` / `30` | 同上，慢组拖住整个请求 |

恢复方式（任选其一）：

1. 直接把 `_local-only\llm-gateway-config.local.json`（2026-12-07 的快照，就是当前生效的这份）复制回 `llm\gateway-config.json`；
2. 或者只改上面四处，保留你在仓库侧新加的其它配置。

改完必须重启 8797 才生效（守护进程会自动拉起，见第四节）。

## 二、模型的启用/停用状态（`groups[].members[].enabled`）

这部分仓库和本机差得比较多，属于"止血时临时停掉的一批模型"，恢复时按需处理，不一定要整体覆盖：

| 组 | 本机（总数 / 启用） | 仓库（总数 / 启用） |
|---|---|---|
| unorouter | 233 / 131 | 215 / 161 |
| internai | 10 / **0**（整组停用） | 11 / 11 |
| modelscope | 34 / 18 | 32 / 18 |
| amd | 16 / 15 | 14 / 13 |
| kilo | 14 / 10 | 13 / 10 |
| requesty | 4 / 3 | 4 / 4 |
| ovhcloud | 19 / 17 | 19 / 17 |
| 合计 | **399 / 235** | 377 / 275 |

说明：本机比仓库少启用 40 个成员，主要是 unorouter 里那批常年 429 / 额度耗尽的模型被关掉了，以及 internai 整组关掉。**如果只想恢复"止血"效果而不想动模型清单，就只做第一节那四处，不要整体覆盖这个文件**——整套覆盖会把 unorouter 那 30 个已关掉的模型重新打开，额度耗尽时的 429 风暴会回来。

## 二·补　agnes 域名已切到备用（2026-12-07 21:18）

国际站主域名 `apihub.agnes-ai.com` 当天被 DNS 污染 + TLS 阻断，改用备用域名 `apihub.agnes-ai.cn`（实测同一套 key、同样 13 个模型，含 image-2.0-flash，对话 0.9s、出图正常）。

改了四处（同一套 key，没动凭证库）：

| 文件 | 字段 | 新值 |
|---|---|---|
| `llm/gateway-config.json` | `groups[agnes].base_url` | `https://apihub.agnes-ai.cn/v1` |
| `image/image-config.json` | `groups[agnes-image].base_url` | `https://apihub.agnes-ai.cn/v1` |
| `video/video-config.json` | `groups[agnes-video].base_url` | `https://apihub.agnes-ai.cn/v1` |
| `video/video-config.json` | `groups[agnes-video].poll.url` | `https://apihub.agnes-ai.cn/agnesapi` |

视频那条最容易漏：轮询地址是独立字段，只改 `base_url` 会出现"提交成功、轮询打回被墙的主域名、任务永远出不来"。

回滚（三个文件一起回退）：

```powershell
$d='E:\mayuh\AI\EnhancedGatewaysPlus'
Copy-Item "$d\llm\gateway-config.json.bak-cn-20261207-211839"   "$d\llm\gateway-config.json" -Force
Copy-Item "$d\image\image-config.json.bak-cn-20261207-211839"   "$d\image\image-config.json" -Force
Copy-Item "$d\video\video-config.json.bak-cn-20261207-211839"   "$d\video\video-config.json" -Force
```

然后在面板上依次重启 llm / image / video。

**已升级为自动主备**（2026-12-07 夜，提交 `dbeac07`）：不再是"硬指向备用、没有兜底"。三份配置的 agnes 组都加了 `base_urls`（主 `.com` 在前、备 `.cn` 在后），由 `shared/host_guard.py` 在后台探测选路——主域名恢复就自动回切，再被阻断就自动切回备用。详见第七节。

## 三、看着不一样、但不用管的差异

下面这些在逐文件比对时哈希不同，实际不影响运行，别浪费时间"修"：

- `tts/tts-config.json`：仓库里 `ffmpeg_path` 是 `E:/<USER>/AI/OpenMontage/tools/ffmpeg/ffmpeg.exe`，本机是 `E:/mayuh/...`。这是仓库侧的脱敏占位。
- `tts/tts-gateway.py`、`shared/crypto_dpapi.py`、`tests/test_p16_streaks.py`：各差 1–2 行，全部是仓库侧把本机路径换成 `<USER>`、把示例密钥换成 `<EXAMPLE>`。逻辑一致。
- `scripts\*.bat`、`llm\start-llm.bat`、`tts\start-tts.bat`、`video\*.bat`、`control-panel\*.bat` 等：逐行内容完全相同，只是文件编码/换行（本机 CRLF，仓库 LF）。`git diff` 甚至识别不出文本改动。
- `docs\*.md`：文档措辞版本差异，无功能影响。
- `llm/usage-state.json`、`shared/novai-daily.json`、`enh_state\async-tasks\*`、`dead-models.json`：都是运行期状态，本来就该各机各一份，不要同步。

## 四、恢复后的验证

```powershell
# 1) 起 8797（守护进程托管：非 0 退出按 3→5→10→30→60 秒退避重启，code 0 不重启，.stop-gateway 可中止）
python "E:\mayuh\AI\EnhancedGatewaysPlus\shared\supervise.py" --dir "E:\mayuh\AI\EnhancedGatewaysPlus\llm" --script free_llm_gateway.py
# 或者在面板 http://127.0.0.1:8897/ 上点「启动」

# 2) 确认起来了、成员数对得上（本机当前是 383）
$s = curl.exe -s --max-time 8 http://127.0.0.1:8797/status | ConvertFrom-Json
"req_limit=$($s.requesty_limit)  members=$((($s.groups | Measure-Object -Property members_total -Sum).Sum))"

# 3) 确认第一节那四处配置在文件里（/status 不暴露这几个字段，只能读文件）
python -c "import json;c=json.load(open(r'E:\mayuh\AI\EnhancedGatewaysPlus\llm\gateway-config.json',encoding='utf-8'));print('max_request_sec=',c.get('max_request_sec'));print('timeout cooldown=',c['cooldown_seconds']['timeout']);print({g['name']:g.get('request_timeout_sec') for g in c['groups'] if g['name'] in ('internai','requesty','kilo','ovhcloud')})"

# 4) 跑一遍自测（会跳过需要临时容器/中继的 p23）
powershell -File "C:\Users\mayuh\AppData\Local\Temp\eg_run_all_tests.ps1"
```

期望看到：`max_request_sec= 90`、`timeout cooldown= 600`、四个组都是 `12`。8798（图片）启动用 `C:\Users\mayuh\AppData\Local\Temp\eg_start_image.ps1`，它会解析 `shared\env.local.bat`、清代理、删哨兵再轮询端口。

注意 8796（TTS）目前是你手动停掉的状态，`.stop-gateway` 哨兵在，恢复配置时**不要顺手把它拉起来**。8799（视频）现在是在跑的。

## 五、`_local-only\` 目录

- `llm-gateway-config.local.json` — 2026-12-07 生效中的 LLM 配置快照（含 19 个凭证引用，**不要提交、不要外传**）
- `tts-config.local.json` — 本机 TTS 配置快照（含本机 ffmpeg 真实路径）

这个目录**不属于仓库**。如果以后要 `Copy-Item` 整个部署目录到 `-github`，记得排除 `_local-only\`、`image\outputs\`、`enh_state\`、`logs\`、`control-panel\.run\`、`control-panel\cp*.out|err`。

## 六、视频队满提交预算（2026-12-07 夜，已入仓库）

**问题**：队满（`video_queue_full`）是免费池常态，但旧代码让 `payload.wait` 兼任"提交段预算"。调用方为避开"网关替我们等"一直传 `wait=1`，于是队满只发一次 POST、1~2 秒就 503 —— 无人值守时整段白失败，只能人重跑。

**改动**（`video/video-gateway.py` + `video/video-config.json`，提交 `a6c6162`）：

- 新增 `queue_full_budget_sec`，默认 **240**：队满时在请求内最多占多久，与 `wait` 解耦
- 队满等待改为递增退避 30 → 60 → 120（`queue_full_retry=3` 即最多 4 次 POST），超出预算立刻收手
- `wait >= 30` 时仍按调用方预算封顶（它更清楚自己还剩多少）；`wait=1` 不再被当成"只能等 1 秒"
- 外层 `_retry`（原 300s）改为与队满重试**共享同一剩余额度**，避免 210s + 300s 叠加、超过调用方 300s 的 POST 超时
- 503 响应新增 `queue_full_budget_sec` / `submit_waited_sec`，一眼能看出是"等满了"还是"根本排不上"

**实测**（2026-12-07 22:0x，队列持续满载时）：

| 场景 | 结果 |
| --- | --- |
| `wait=45` | 32s 返回 503，`budget=45 waited=32 attempts=2` |
| 不带 wait（默认 240） | 216s 返回 503，`budget=240 waited=215 attempts=4` |

两者都落在调用方 300s POST 超时内，不会再出现"调用方已断、网关还在提"的僵尸任务。自测 `tests/selftest_p11_video_delivery.py` 35/35 全绿。

**调参**：想把"排队等到出片"的概率拉高，就加大 `queue_full_budget_sec`（同时确认调用方 POST 超时也够长，否则更长的等待只会变成僵尸）；想更快失败就调小。

**回滚**：`git revert a6c6162` 后把 `video\video-gateway.py` 从 `-github` 拷回部署目录，再用面板 `POST /api/restart {"gw":"video"}` 重启。

### 6.1 任务等待上限校准（同日，提交 `8c69d8c`）

`task_max_wait_sec` 原来是 **3600**，比任何调用方的耐心都长——同步串行的调用方轮询约 13 分钟（100×8s）就放弃，异步方预算也有限，于是"超时任务"实际是"出了没人要"。改为：

- 全局默认 **900s**（4~12 秒短片在免费池的现实上界，留了余量）
- 新增每请求覆盖 `max_wait_sec` / `task_timeout_sec`（夹在 60~86400），存在任务的 `timeout_sec` 字段，`_poll_tick` 按任务自己的上限判超时
- 这两个字段不进参数指纹，改等待上限不会被误判成"参数不同"另起任务

**调用方已对齐（2026-12-07，`shuohao-studio-next` 提交 `1210606`）**：`scripts/provider_gen.py` 提交视频时带 `max_wait_sec=780`（`video_task_wait()`，`SHUOHAO_VIDEO_TASK_WAIT` 可调），只对 8799 传，直连上游不传。这样网关会在调用方轮询放弃之前判失败，不再出现"出了没人要"。

**实测**：`_task_timeout_override` → 不传 `None`、1800→1800、5→60、999999→86400、`abc`→`None`；p11 35/35 全绿；带 `max_wait_sec` 的真实请求返回 503 `queue_full`（未被当成非法字段）。

## 七、主备域名自动切换（`host_guard`，2026-12-07 夜，已入仓库 `dbeac07`）

**它解决什么**：agnes 国际站有主 `apihub.agnes-ai.com`、备 `apihub.agnes-ai.cn`，同后端同 key。主域名被网络层掐掉时（DNS 污染 + TLS SNI RST），换域名立刻就好——但手工改配置只能救一次，下次反过来没人管。

**怎么配**（已加在三份配置的 agnes 组上，仓库里也有）：

```json
"base_url": "https://apihub.agnes-ai.com/v1",
"base_urls": ["https://apihub.agnes-ai.com/v1", "https://apihub.agnes-ai.cn/v1"],
"host_guard": {"enabled": true, "probe_ttl_sec": 60, "probe_timeout_sec": 2.5}
```

**怎么选路**：`base_urls` 按优先级，第一个是正式域名。后台线程每 15 秒巡检一次，探测结果缓存 60 秒；主域名通就用主，不通就用备，恢复后自动回切。视频组的 `poll.url` 跟随切换（只换 origin，`/agnesapi` 路径原样）。

**边界（刻意不做）**：

- 只改**内存**里的 `base_url` / `poll.url`，**不写回配置文件**——切域名是运行时状态，落盘会把一次临时故障固化成"本机配置差异"，以后同步仓库反而分不清哪些是真配置
- 不在请求路径上探测：探测全在后台线程，请求不会因为探测变慢
- 两个域名都不通时**保持现状**，不在坏域名之间来回跳
- 不做业务判定（余额/限流/模型可用性），只判"能不能建 TLS"

**看它有没有在干活**：三个网关的日志里各有一行

```
host_guard: 组 agnes 使用 https://apihub.agnes-ai.cn/v1 (探测通过)
host_guard: 巡检线程已启动 (每 15s)
```

发生切换时会额外打一条 `域名 A -> B`。想临时关掉，把组的 `host_guard.enabled` 改 `false` 重启即可（`base_urls` 也可以整段删掉，行为退回"只用 base_url"）。

**实测**：主域名探测 `False` / 备用 `True`；死主域名正确回退；两个都通时按顺序取第一个；全挂保持现状不抖动；`enabled=false` 一个字不动；巡检线程 11 秒内跑了 3 轮。链路验证 LLM 1s 200、图片 18s 出图、视频 32s 队满（预算 45 生效）；p6 33 / p7 42 / p18 9 / p11 35 全绿。

**注意**：本机 `base_url` 目前仍是 `.cn`，这已经不重要了——守卫会按 `base_urls` 重新选，主域名一恢复就会自己切回 `.com`。

### 7.1 面板可见（提交 `e8ced58`）

模型管理页每个组标题下多一个徽标：

- `● apihub.agnes-ai.cn`（绿）= 当前实际在用这个域名，探测通过
- `● apihub.agnes-ai.cn（已切）`（绿）= 配置里写的是另一个域名，运行时被守卫切走了；鼠标悬停能看到"配置写的是 X，当前实际使用 Y"
- 橙字 `探测失败` = 该域名连不上

**为什么要显示**：配置文件的 `base_url` 只是"写在磁盘上的值"，运行时可能已经换成备用域名。不显示就会出现"文件里明明写着主域名，怎么还在正常出片"这种说不清的状态。

**怎么验证的**：临时把图片组 `base_url` 改回 `.com` 重启，徽标显示「● apihub.agnes-ai.cn（已切）」，同时真实出图 44 秒成功（确实走的备用域名）；随后恢复配置为 `.cn` 并重启，徽标回到普通形态。
---

## 八、agnes 国内站（`api.agnes-ai.cn`）三组（提交 `1bacd34`）

**必须分清两件不同的事**：

| | 域名 | 谁能用 |
|---|---|---|
| 国际站 + 其备用域名 | `apihub.agnes-ai.com/v1`（主）/ `apihub.agnes-ai.cn/v1`（备） | 原有三把 key（`agnes#0/#1/#2`），两个域名互相通用 |
| 国内站 | `api.agnes-ai.cn/v1` | 只有新加的两把 key（`agnes-cn#0/#1`）。国际站 key 打这里 `Invalid token`，国内站 key 打国际站同样不行 |

所以国内站不能塞进 `agnes` 组的多 key 池——它必须单独成组、单独配域名。

### 8.1 新增的三组

| 网关 | 组名 | 模型 | 备注 |
|---|---|---|---|
| llm (8797) | `agnes-cn` | `agnes-3.0-flash` | 只启用这一个，按你给的清单 |
| image (8798) | `agnes-cn-image` | `agnes-image-2.5-flash`、`agnes-image-2.1-flash` | 国内站**没有** `agnes-image-2.0-flash`（`/models` 里就没有） |
| video (8799) | `agnes-cn-video` | `agnes-video-2.5-flash` | 轮询 `https://api.agnes-ai.cn/agnesapi`（实测返回"任务不存在"404 JSON，路径正确） |

三组都插在各自国际站组的**后面**，所以默认路由优先级不变：能用国际站就用国际站，国际站 key 冷却/不可用时才落到国内站。

国内站组**没有** `base_urls` 和 `host_guard`，因为它只有一个域名，主备切换无从谈起（`host_guard.apply_group` 见到没有 `base_urls` 会直接跳过）。

### 8.2 凭证槽位

`agnes-cn#0`、`agnes-cn#1`，provider 记为 `agnes-cn`（不写 `agnes`，避免和国际站那三把混在一起看错）；三组各自引用 `ref:agnes-cn#0` / `#1`。

面板"凭证管理"页可直接看到这两个槽位的 `used_by`：
`llm:agnes-cn#k0; image:agnes-cn-image#k0; video:agnes-cn-video#k0`（`#1` 同理）。改动凭证后网关需要重启才生效（面板更新 key 时会自动重启引用它的网关）。

### 8.3 国内站视频不接受 `aspect_ratio`

实测（2026-12-08 00:29，真实调用方请求）：

```
POST api.agnes-ai.cn/v1/videos
HTTP 400 {"code":"invalid_request","message":"keyframe 模式不能设置 aspect_ratio，输出宽高比跟随输入图片"}
```

国际站同样的请求不拒（直接 503 队满）。所以 `agnes-cn-video` 组加了 `"keyframe_drop_aspect_ratio": true`，只在 `mode=keyframe`（带参考帧/尾帧）时把 `aspect_ratio` 去掉。代价是：**走国内站出片时，成片比例由输入尾帧决定**，不再是调用方指定的比例。尾帧本来就是同场景上一段的画面，比例一致，实际无影响；但如果是横竖混剪的流水线，需要注意这一条。

### 8.4 什么时候会被自动改写

`shared/auto_discover.py` 会周期性重写 `*-config.json`（生成 `.bak-auto-discover-*`）。它只动带 `auto_discovered: true` 的组，不会碰 `agnes*` 这些手工组；但它是"读全量配置 → 整体写回"，如果它读的瞬间正好在手改配置，你的改动会被它写回旧值覆盖（本次临时把 `agnes-image` 设成 `enabled: false` 做测试，就被它按旧内存值写回了 `true`）。**手工改配置前后都 `grep` 一眼确认落地，别只看编辑器。**

---

## 九、队满重试改成"跨组整轮"（提交 `8497c64`）

**改之前长什么样**（真实日志，2026-12-08 00:33 那次失败）：

```
agnes-cn-video::k0 503 排队
等待 30s  → agnes-cn-video::k1 503
等待 60s  → agnes-cn-video::k0 503
等待 120s → agnes-cn-video::k1 503
才轮到 agnes-video::k0 503
```

3 分 33 秒，240 秒的提交预算全耗在第一个组里，另一组一次都没被试过。多一个组等于白加。

**现在**：一轮 = 按组顺序把每个组的每把 key 各试一次；一轮全满才等一次，等完整轮重来。

```
第 1 轮: agnes-video k0 → k1 → k2 → agnes-cn-video k0 → k1   （组内试完立刻换组，不睡）
等待 30s
第 2 轮: 同上顺序再来一遍
等待 60s / 第 3 轮 / 等待 120s / 第 4 轮
```

配套三件事：

1. **候选先按组归拢**。`build_candidates()` 原来按 `(order, key_id, model)` 全局排序，会把候选交错成 `g1k0, g2k0, g1k1, g2k1`——那样"一轮"就没法定义成"某组的 key 全试完"。现在按"组首次出现的次序"做稳定排序，组内顺序、点名模型的优先级都不变。
2. **队满冷却的 key 在本次请求的后续轮里放行**。队满会把该 key 冷却 120 秒，不放行的话第二轮开始一把都发不出去，等于只剩一轮。其他并发请求仍然按冷却避让。
3. 退避仍是 30 → 60 → 120，总时长仍受 `queue_full_budget_sec`（240）和调用方 `wait`（≥30 时）双重封顶；预算不够再等就收手，返回真实 503。

**自测**：`tests/selftest_p26_queue_rounds.py`（6/6），断言轮转顺序、退避、预算、冷却放行、单组退化。回归 p11 35/35、p12 26/26、p18 9/9、p10 62/62。

**代价**：一次请求最多会对每个上游各发 4 次 POST（4 轮），比原来对第一个组发 4 次、其余组 0~1 次更"均匀"。队列满时上游本来就在拒，多几次 503 不影响配额；但如果哪天某个组对"请求频率"敏感，需要单独给它加冷却或降到 2 轮。

### 8.5 国内站成员的优先级（`order`）

国内站成员一律 `order: 100` 起（image 是 100/101，llm 与 video 各 100）。

原因：`build_candidates()` 是按成员 `order` 排序的，国内站最初沿用 1/2，结果候选顺序变成"国内站 k0 → 国际站 k0 → …"——实测请求先打国内站，与国际站优先的原意相反。改成 100 之后，顺序回到：国际站全部 key 先试，再落到国内站。核对方式：

```
build_candidates(model_filter="agnes-video-2.5-flash")
→ agnes-video k0 / k1 / k2 → agnes-cn-video k0 / k1
```

## 十、平滑停机 / 停机补偿 / 下载原子性（2026-12-08）

**10.1 为什么要做**：面板"停止"原来是 `taskkill /f`，正在下载的成片当场被杀；任务留在 `processing`，重启虽能续跑，但停超过 15 分钟（`task_max_wait_sec`）就会被判超时失败，上游成片白丢。

**10.2 平滑停机**：视频网关新增 `POST /admin/shutdown`（body 可带 `drain_sec`，默认取配置 `stop_drain_sec=45`）。收到后置 `STOP_EVENT`：轮询线程不再领新任务，等在飞任务（`_INFLIGHT`）最多 drain 秒后退出。
面板 `stop_gateway()` 先调这个端点，等端口关闭即返回 `graceful: true`；只有连不上/没该端点时才退回原来的多重 taskkill（LLM/图片/TTS 无此端点，行为不变）。实测：`{"ok":true,...,"graceful":true,"killed":[]}`，日志 `平滑停机: 在飞 0 个, 已全部完成; 退出`。

**10.3 停机补偿**：轮询线程每轮写心跳 `video/video-heartbeat.json`（pid/ts/status）。启动时读心跳算停机时长，≥60s 就把它累加进 `processing` 任务的 `_paused_sec`；超时判定改为 `now - created_at - _paused_sec > 超时上限`，即**网关关着的这段时间不算任务等待**，停一小时再启动也不会误杀。

**10.4 下载原子性**：`gw_core.download_to_file()` 改为流式写 `xxx.mp4.part` 再 `os.replace()` 改名。中途被杀不会留下截断 mp4；启动时清理输出目录残留 `.part`。内存占用也从"整段读入"降到 1MB 分块。

**10.5 测试**：`tests/selftest_p26_queue_rounds.py` 扩到 16 项，新增 R11（停机时长从超时里扣除 / 无补偿照旧超时）、R12（`_drain_wait` 等在飞清空、无在飞立即返回）、R13（下载失败不留 `.mp4` / `.part`）。

## 十一、组偏好 priority / Responses 图片透传（2026-12-15）

**11.1 为什么做**：`model=auto` 此前只按 `out_max` 适配度分档，档内顺序完全由 round-robin 决定，"让某个组当首选"没有任何开关。实测 agnes 首 pick 只有 0.9%：看着配置在、key 通，实际几乎不接单。另一头，Responses 适配把 `input_image` 一律转成字面量 `"[image]"`，上游根本没看到图，视觉请求静默退化成纯文本。

**11.2 priority 语义**：配置里给组（或成员）加 `"priority": 100`（缺省 0，成员覆盖组级）。`shared/capability_route.py` 在**档内**按 priority 降序稳定排序，同优先级保持轮转随机性；优先级不跨档 —— 装不下的成员不会因为优先高就抢到 fit 前面（那是输出预算判定的职责）。没写 `max_tokens` 的 auto 短请求同样生效（否则"首选"只在大请求上有效，小请求静默回随机轮转）。日志新增 `prio=` 与 `reason=group_priority`。

**11.3 本机配置**：`llm/gateway-config.json` 的 `agnes` 与 `agnes-cn` 两组加 `"priority": 100`；两组的 `agnes-3.0-flash` 成员补 `out_max: 65536`、`vision: true`、`capabilities: ["text","image"]`（依据官方规格：上下文 512K、最大输出 65,536、输入含图像 URL 与视频画面）。**这些只在本机配置里，仓库不跟踪**；换机/重装后要手动补，否则 agnes 会退回 unknown 档、排到 80 位之后。

**11.4 Responses 图片透传**：`core/protocols._responses_to_openai` 的 `input_image`/`image_url` 转成 chat 的 `image_url` content part（支持 http(s) 与 `data:` base64，`detail` 透传）；system/developer 消息里的图仍按 `"[image]"` 文本展开。纯文本输入路径逐字不变。

**11.5 测试**：`tests/selftest_p27_group_priority.py` 36 项（档内优先不跨档 / 无 priority 零副作用 / 脏值不崩 / build_candidates 注入 / 图片透传含 detail 与 system 例外 / Responses 其余字段回归）。回归：p14 40、p22 23、p6 33、p20 34、p9 47 全过。

**11.6 真机验证**：`auto` 请求日志 `capability-route: ... -> agnes-cn::agnes-3.0-flash (fit=218, prio=100)`，attempt 1 成功；`/v1/responses` 带两帧 `input_image`（data URI）回答 `红色, 蓝色`，`input_tokens=305`；流式 `capability-route(stream) ... prio=100`，SSE 正常到 `[DONE]`。

## 十二、视频参考素材上限（2026-12-17，已入仓库）

**12.1 为什么做**：agnes 视频单次 `images` 最多 5 张，第 6 张起整请求 400 `invalid_request`（`data.max_images=5`，国内站中文同义「images 数量不能超过 5」）。此前网关原样转发，调用方一旦送 6 张，5 把 key（国际站 k0/k1/k2 + 国内站 k0/k1）会逐个撞同一个 400，白跑 1m17s–3m47s 后任务记「失败」。调用方已自己压到 5 张，但网关侧不能依赖调用方自觉：任何人接进来都能触发这三分钟空转。

**12.2 语义**：上限写在配置 `reference_limits` 里，按 **顶层 → 组 → 成员** 三层合并，后者覆盖前者；只有显式写了某键（且非 `None`）才生效，`0` = 该层明确"不限"，脏值（负数/非数字）跳过当没配。字段映射到三类预算：`images`/`reference_images` → 图片，`reference_videos` → 视频，`audios`/`reference_audios` → 音频，三类各自独立计数。超限时按**调用方给的顺序保留前 N 项**（顺序即优先级），所以调用方"人物+场景优先、关键帧仅余量"的排法天然生效。

**12.3 留痕（不做静默截断）**：三处同时留 —— ① 日志 `WARNING images 超出模型参考上限(5): 6 -> 5, 丢弃 1 项(保留前 5 项)`；② 转发体内部字段 `_eg_ref_capped = {字段: {kept, dropped, limit}}`（进任务 JSON，便于事后追为什么少了一张）；③ `_strip_internal()` 在两处 `http_post_json` 前剥掉所有下划线前缀键，内部留痕绝不发往上游。

**12.4 位置**：`normalize_video_params()` 里放在 `gw_core.prepare_neg_for_member()` 之后、`_shrink_ref_images()` 之前 —— 已注定要丢的图不必先做 700KB 重编码。

**12.5 本机/仓库配置**：`agnes-video`、`agnes-cn-video` 两组各加 `"reference_limits": {"images": 5}`（带 `_note`，`_note` 只作注释，代码忽略）。`zhipu-video` / `novai-video` / `local-comfyui-wan` 未设，零影响。

**12.6 测试**：`tests/selftest_p28_video_ref_limits.py` 29 项（截断与不变 / 三层覆盖 / 显式 0 / 脏值 / 三类独立与 `reference_images` 共享图片预算 / 端到端 normalize 6→5 / `_strip_internal` 剥净 / 真实配置核对 / mode 互斥不回归）。回归：p12 26、p18 9、p26 16、p11 35 全过。

**12.7 真机验证**：graceful 重启后（`graceful=true, stopped=true`）发 6 张图探针，日志出现 `images 超出模型参考上限(5): 6 -> 5, 丢弃 1 项(保留前 5 项)`，上游报错从"图片超过 5 张"变成"单边像素需 256–5760"，证明送到上游的已是 5 张。另有独立事实：agnes 对 `images` 里每张图的**边长**要求 256–5760 px，过小的探针图会被同样的 400 挡下。

**12.8 为什么上限不靠"同步时拿"**：2026-12-17 真机拉了两个 agnes 站的 `/v1/models`，返回只有 `id` / `object` / `created` / `owned_by` / `supported_endpoint_types` —— 没有参考数量、没有 `max_seconds`、没有像素。OpenAI 的 `/models` 规范里也没有这些字段，所以"能拿到就填"在标准端点上永远填不上。真正的权威信号是 400 错误体：上游被拒时自己把数字写出来（`data.max_images=5` + `param`），而且必然会出现。

**12.9 撞错学习（落库）**：`video/video-gateway.py` 加了 `_parse_ref_limit_error()` / `_learn_from_error()` / `_learned_*`。提交路径与二阶段重试路径收到 4xx 且属 `invalid_request` 时，从错误体里解析 `max_images` / `max_videos` / `max_audios`（也支持 `error.data` 嵌套、以及 message 里的 `more than N items`、"不能超过 N"/"最多 N" 中文回退），落到 `enh_state/ref_limits_learned.json`，记 `limit / source=upstream_error / field / param / observed(本次发出几张) / at_ts`。

生效优先级 **手工 `reference_limits` > 学到值 > 不限**：手工只要显式写过某类（含显式 `0`=不限），该类就与学到值无关；学到值只填空，绝不覆盖人的判断。截断留痕里的 `source` 与日志都会写明 `manual` / `learned`。

学到值带 TTL（`reference_limits_learned_ttl_days`，默认 30 天；显式 `0` = 不过期），上游放宽后不会永久卡旧值。查看 `GET /admin/ref_limits`（每个成员的生效上限与来源），清除 `POST /admin/ref_limits/clear`（body 可带 `group` / `model` / `kind`，空 body 全清）。

**12.10 测试与真机验证**：`tests/selftest_p29_ref_limits_learn.py` 38 项（400 错误体解析 10 项 / 学习落库 10 项 / 优先级 6 项 / TTL 2 项 / 端到端截断与来源 5 项 / 清除 5 项）。p28 同步做了隔离（把 `LEARNED_PATH` 指向临时文件），否则真机学到值会让 p28 的"未配上限就不截断"假失败；p28 仍 29/29，回归 p12 26、p18 9、p26 16、p11 35、p27 36 全过。

真机：agnes 队列当时全在 429/队满，用真上游制造 `max_images` 400 的时机不可控（探针请求 203s 全部落在冷却里，连 POST 都没发出去），所以改用**本地假上游**验证线路：临时插一个指向 `127.0.0.1:8790` 的 `probe-learn` 组，发 6 张图 → 网关收到 400 → 落库 `{limit:5, field:"max_images", observed:6}` → `/admin/ref_limits` 立刻显示该成员 `sources={images:"learned"}` → `clear` 删除 1 条 → 配置逐字节还原（组顺序、`images:5` 两处均未变）。这条链路验证的是"钩子确实挂在提交路径上"，单元测试验证的是解析与语义。
