# P16: 失败模式治理 + need 内容预估

> 状态: **已完成并上线** (2026-11-27 21:47 重启生效)
> 代码: `llm/free_llm_gateway.py` + `shared/need_estimate.py`
> 自测: `tests/test_p16_streaks.py` (ALL PASS)

## 一、解决的三个问题

### 1. 超时 (HTTP 0) 反复复活
旧行为: 固定 120s 冷却, 慢上游每 2 分钟被重新拉起来撞一次, 把请求总时限烧光。

新行为: 按「同成员连续超时次数」递进冷却

| 连续第几次 | 冷却时长 |
|---|---|
| 1 | 120s (config.cooldown_seconds.timeout) |
| 2 | 1h |
| ≥3 | 24h (封顶) |

- 30 分钟内没再犯 → 计数自动清零 (不必等永久过期)
- 成功一次 → 立即清零

### 2. 未知 4xx 反复撞同一个错
旧行为: 固定 30s 冷却 → 必然再撞同一个参数错, 每次白耗一轮。

新行为: 按「同成员 + 同错误签名」递进

| 连续第几次 | 冷却 | 附加动作 |
|---|---|---|
| 1 | 30s | — |
| 2 | 1h | — |
| ≥3 | 24h | **mark_dead()** 进自动同步剔除名单 |

- 签名取自 `_err_signature(status, body)`, 不同签名各自计数, 互不叠加
- 30 分钟窗口 / 成功清零, 同上

### 3. 调用方 max_tokens 虚高
旧行为: 调用方一律传 8192/16192 → 路由把请求推给 64k 大模型 (慢/贵/易 429), 本来 4096 就够。

新行为: 按 payload 内容预估 need, **只用于选模型, 不改发给上游的 max_tokens**

```
content_estimate:  max(4096,
                       N × 每元素token × 1.5,
                       输入token × 0.3,
                       JSON/结构化标记 ? 4096×1.2)

estimate_need:     用户值 <= 预估×1.5  → 原样返回 (零副作用)
                   用户值 >  预估×1.5  → max(4096, 预估×1.2), 且永不超用户值
```

实测收敛结果:

| 场景 | 调用方值 | 实际 route_need |
|---|---|---|
| 生成 3 集大纲 | 16192 | **4915** |
| 简单问答 "什么是Python" | 16192 | **4915** |
| 改错别字 | 8192 | **4915** |
| 20 集 × 1000 字 | 16192 | 16192 (不砍) |
| 10 集 × 800 字 | 16192 | 16192 (12000×1.5=18000 > 16192) |
| 小请求 max_tokens=512 | 512 | 512 (不放大) |

开关: `config.need_estimate.enabled` (缺省 **开**); 设 false 完全回退旧行为。

## 二、代码落点

### shared/need_estimate.py
- `content_estimate(payload, floor, default_per_elem)` — 抽信号 (数量 N / 单元素字数 / 结构化标记 / 输入长度)
- `estimate_need(payload, user_max_tokens, enabled, ...)` — 保守收敛, 保证 `<= user_max_tokens`
- `cfg_enabled(cfg)` — 读开关, 缺省开

### llm/free_llm_gateway.py
| 位置 | 内容 |
|---|---|
| import 区 | `import need_estimate as NEED_EST` |
| `_ob_cfg()` 后 | `_route_need(payload)` — 异常一律回落用户原值 |
| 非流式路由 | `CAPROUTE.plan(..., _need_route, ...)` + 收敛日志 |
| 流式路由 | 同上 (`_need_route2`) |
| P6 硬筛 | `_need_out = _route_need(payload)` (与路由同口径, 避免自相矛盾) |
| 全局结构 | `_TIMEOUT_STREAK` / `_UNKNOWN_STREAK` + 两把锁 |
| `_note_timeout_streak(mk)` | 120s → 1h → 24h, 30 分钟窗口重置 |
| `_note_unknown_streak(mk,sig,status)` | 30s → 1h → 24h, 分签名 |
| `_clear_failure_streaks(mk)` | 成功清零 |
| `_p16_stats()` | 快照 (只报 1 小时内) |
| 成功路径 | `_clear_failure_streaks(mk)` 紧跟 `KEY_STATS.record_success` |
| 超时分支 | `CD.set(mk, _tsec, "timeout HTTP0 x{n}")` |
| 其他 4xx | `CD.set(mk, _usec, ...)` + `_un >= 3` 时 `mark_dead` |
| 路由 | 新增 `GET /admin/streaks` |

## 三、验证结果

### 单测 (tests/test_p16_streaks.py) — ALL PASS
```
timeout #1 120s / #2 3600s / #3 86400s / #4#5 封顶           PASS
30 分钟窗口过期后计数重置为 1                                 PASS
unknown #1 30s / #2 1h / #3 24h + 标死阈值                    PASS
不同签名分开计数                                              PASS
成功路径清零 (两类计数)                                        PASS
/admin/streaks 快照结构                                       PASS
need 预估: 收敛/不砍/不放大/开关关闭/无 max_tokens              PASS
```

### 真实环境
```
21:47:06 need-estimate: user_max=16192 -> route_need=4915 (upstream unchanged)
21:47:06 capability-route: requested=auto need=4915 reason=auto_capability -> unorouter::gpt-6:free (fit=271)
        → HTTP 200, finish_reason=stop, 20.6s

GET /admin/streaks:
{"timeout_streaks": {
   "requesty::nvidia/nemotron-3-ultra-550b-a55b::main": {"count": 1, "age_sec": 139},
   "kilo::nvidia/nemotron-3-ultra-550b-a55b:free::auto": {"count": 1, "age_sec": 64},
   "amd::DeepSeek-V4-Flash::main": {"count": 1, "age_sec": 11}},
 "unknown_streaks": {}}
```
→ 超时计数已在生产流量中真实累积, 递进机制生效。

## 四、运维

```bash
# 看两类失败计数 (只看 1 小时内的)
curl -s http://127.0.0.1:8797/admin/streaks

# 日志关键字
grep -E "need-estimate|timeout-streak|unknown-4xx" gateway-p16.log

# 关掉 need 预估 (改 gateway-config.json 后重启)
{"need_estimate": {"enabled": false}}
```

## 五、已知边界

1. **need 预估是启发式**: 只在内容里有明确数量/字数信号时准。无信号时按 floor=4096 处理 —— 对"没写 max_tokens"的请求完全不介入。
2. **绝不向上放大**: 用户给小值不会被 P16 变大, 防止越权。
3. **不改上游 max_tokens**: 用户真要长内容不会被砍; 代价是上游仍按原值算预算 (可能比实际需要多占额度)。
4. **超时第 3 次即 24h**: 30 分钟窗口内连续 3 次超时基本可判定上游不可用; 若上游偶尔抖动会有误杀风险, 但成功一次即清零。
5. **纯内存**: 网关重启后计数归零, 不持久化 (刻意如此, 避免历史包袱长期惩罚)。
