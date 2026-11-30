# P8：上游「用 4xx 报内部故障」的识别与止损

> 触发实例：2026-11-24 20:2x，ModelScope 对 `nex-agi/Nex-N2.5-Pro` 返回
> `HTTP 400 {"error":{"message":"routed_dp_rank=2 out of range [0, 1)", "type":"invalid_request_error", "code":"invalid_request"}}`

## 1. 这条报错到底是什么

`routed_dp_rank=2 out of range [0, 1)` 是上游路由层把请求派到了**不存在的并行实例索引**上：
该模型当前只部署了 1 个数据并行副本（rank 有效范围 `[0, 1)`），路由器却给出了 rank=2。

判断依据：
- 报文里 `param` 为空 —— 不是参数校验失败（参数错会明确指出是哪个字段）
- `routed_dp_rank` / `out of range [a, b)` 是服务端内部索引
- 同一个请求体换成员就能成功，说明请求本身合规

所以它**不是**以下任何一种：

| 不是 | 为什么 |
|---|---|
| 我们的 `messages/temperature` 参数错 | 参数错不会提 `dp_rank` |
| 模型下线 | 报文没有 `end of life` / `not found`，模型页面仍在线 |
| 限流 | 没有 429、没有 `retry in`、没有配额文案 |
| key 无效 | 401/403 才是 |

它是**上游运维问题**（部署/滚动更新期间路由表与实例数不一致），通常几十分钟内自愈。

## 2. 旧行为的问题

400 落进通用的「其它 4xx」分支：

```python
if KEY_STATS: KEY_STATS.record_failure(mk, "other_error")
CD.set(mk, se_cd, f"other HTTP {status}")   # 30 秒
```

三个副作用：
1. 日志里只写 `http-400`，看不出是上游坏了，排查时会怀疑是我们发错了请求
2. 冷却只有 30 秒，上游没修好之前每 30 秒又会被选中重撞一次
3. 同一个组里有几十个成员，逐个撞下去会把 `max_request_sec`（180s）烧光

## 3. 现在的处理

### 3.1 分类（`is_upstream_routing_fault`）

只认 **400 / 422** 且命中路由/实例层特征：

```
routed_dp_rank, dp_rank, data_parallel / data parallel,
no available instance, no available worker, no healthy upstream,
no available endpoint, routing error / route error,
inference instance, instance not ready,
以及 out of range [a, b) 形式的区间越界
```

刻意**不认**：`invalid_request_error` 这个 type 本身（太宽，真参数错也用它）、
`messages is required`、`bad temperature`、`length limit exceeded`（body 过大）。

### 3.2 冷却（指数退避，不标死）

| 连续第几次 | 冷却 |
|---|---|
| 1 | 60s |
| 2 | 120s |
| 3 | 240s |
| 4+ | 480 / 960 / 1800s（封顶） |

- 配置项：`cooldown_seconds.upstream_fault`（默认 60）、`cooldown_seconds.upstream_fault_max`（默认 1800）
- **10 分钟内没再犯，计数清零** —— 上游修好后立刻恢复正常权重，不会因为历史计数被长期惩罚
- **不写 `dead-models.json`**：这是运维故障，标死会让自动同步把模型从配置里剔除，属于误伤
- `/status` 新增 `upstream_faults`：`{ "组::模型::keyID": {"count": 3, "age_sec": 42} }`（只看最近 1 小时）

### 3.3 组级止损

同一次请求内，同一组命中上游故障的成员数达到阈值，则**本次请求跳过该组剩余成员**（`attempts_log` 记 `sibling-skip (group upstream-fault this request)`）：

- 开了 `skip_siblings_on_ratelimit` 的组：阈值 **2**（这些组本来就是共享限额/共享后端）
- 其它组：阈值 **3**（避免两个模型的部署恰好坏了就误杀整组）

用独立集合 `fault_skip_groups`，不复用 `ratelimited_groups` —— 后者生效还要求组上开那个开关，而「路由层坏了」跟限速无关，不该被开关挡住（modelscope 就没开）。

### 3.4 覆盖的路径

| 路径 | 位置 |
|---|---|
| 精确匹配（用户指定模型） | `_handle_chat_raw` 精确分支 |
| fallback 链 | `_handle_chat_raw` 主循环 |
| 流式 SSE | `_handle_stream` 的 `HTTPError` 分支（补了本作用域的跳过容器与判定） |

### 3.5 面板

模型管理「测试」按钮的分类里新增 `UPSTREAM`，显示为 `✗ 上游内部故障`，
与 `ERROR`（我们这边出错）区分开。判定与网关同源（`_classify_probe` 调用同一个分类器）。

## 4. 验证

```
python tools/selftest_p8_upstream_fault.py     # 30/30
python tools/selftest_p7_upstream_signals.py   # 35/35 回归
python tools/selftest_p6_output_budget.py      # 33/33 回归
```

P8 覆盖：分类器正反例（含 body 过大/参数错/401 不误判）、退避 60→120→240→封顶、
fallback 接线（继续下一成员 + 冷却值 + 不标死）、组级止损（4 成员只撞 3 个）、
精确匹配路径、探测分类 UPSTREAM。

## 5. 与「超时」的关系

这条记录里还有 `modelscope Nex-N2.5-mini` 的 45.3s 读超时，成因不同（见 `P7-UPSTREAM-SIGNALS.md` 第 4 节）：
连上了但上游没在窗口内回包。已由 P7 的「读超时独立冷却 120s」处理。
长文本任务建议调用方用 `stream: true`。

## 6. 回滚

`_backup_p8/` 下有改动前的 `free_llm_gateway.py` / `gateway-config.json` / `index.html`。
只想关掉本行为：把 `cooldown_seconds.upstream_fault` 设为与 `server_error` 相同即可
（分类仍生效，但冷却不再更长）；彻底回滚用备份文件覆盖。
