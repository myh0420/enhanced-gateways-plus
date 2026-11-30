# P6 · 输出预算感知路由（Output Budget）

> 解决：网关日志显示 HTTP 200「成功」，调用方却拿到被截断的 JSON。
> 根因不在本机，而在上游的输出 token 硬顶；但网关此前没有任何机制识别它。

## 1. 现象与铁证

2026-11-24 19:01 的大纲生成，三次重试拿到**字节级完全相同**的 4687 字节半截 JSON，
停在 `"id": "B10",`。网关响应缓存 `enh_state/cache_llm.json` 里存着那次上游响应：

| 字段 | 值 | 含义 |
|---|---|---|
| `finish_reason` | `length` | 上游明确表示「输出达上限被截断」 |
| `completion_tokens` | `1500` | 上游只肯吐 1500 token |
| 调用方请求 | `max_tokens=8192` | 预算远大于上游实际能力 |

两侧代码均无截断逻辑：调用方 `_extract_llm_content` 只做 `json.loads` 取 content；
网关 200 后原样回传 body。所以是**上游截断**，且因为 length 响应被缓存复用，
重试 3 次拿到的都是同一份坏结果。

同时实测：pollinations / agnes 的 `/models` **不提供** `max_output_tokens`
（pollinations 仅 `id/object/created/owned_by`，agnes 多一个
`supported_endpoint_types`），requesty 的 `/models` 直接 403。
**结论：靠目录元数据取不到，必须靠运行时观测补齐。**

## 2. 机制（三处协同）

### 2.1 自动同步时标注
- `sync_one_group()` 拉 `/models` 后，用 `out_budget.extract_upstream_limit()`
  尝试读取 `max_output_tokens / max_completion_tokens / output_tokens /
  max_response_tokens / max_tokens`，以及 OpenRouter 风格的
  `top_provider.max_completion_tokens`、`limits.max_output_tokens`。
- **绝不把 `context_window` / `context_length` 当输出上限**（那是输入窗口，量级差一个数量级）。
- 取不到就保持「未知」，未知成员**不参与硬筛**（避免误杀）。
- `apply_output_budget`（组级，默认 true）可单独关闭。

### 2.2 请求前预估 + 硬筛
`_handle_chat_raw()` 在原有 ctx 窗口筛选旁新增：
- `need = payload.max_tokens`
- 已知 `out_max < need` 的成员 → **不发请求、不进冷却**，
  `attempts_log` 记 `output-budget-too-small (need N > out_max M)`
- **死局兜底**：若没有任何成员（含未知）装得下，不硬筛，退化为 best-effort 放行
  （长请求至少还有机会，而不是直接全耗尽）

### 2.3 成功响应回写观测
每次 200 成功读 `finish_reason` 与 `usage.completion_tokens`：
- `length` 且 `completion_tokens` **明显小于**请求的 `max_tokens`
  → 判定为上游硬顶，记 `out_max`
- `length` 且 `completion_tokens` 接近请求的 `max_tokens`
  → 判定为**调用方自己预算用尽**，**不记天花板**
  （否则一次 `max_tokens=100` 的短请求会把上限压死，误杀所有长请求）
- `stop` 且 `completion_tokens ≥ 旧 out_max` → 上调（上游放宽限制后自动回升）

观测粒度 = **组::模型**（不含 key_id）。1500 这类限制绑在模型/通道上，
同一模型的多个 key 共享。

## 3. 缓存修复（针对「重试拿到同一截断」）

- `core/middleware.py::is_truncated_response()` 识别 `finish_reason=length`
- `CacheStoreMW`：截断响应**不写入缓存**
- `CacheLookupMW`：命中截断响应时 `cache.drop(key)` 并当作 miss，强制回源
- `core/cache.py` 新增 `drop(key)`
- 只作用于 chat 响应结构，image/video 无 `choices` 字段，行为不变

## 4. 配置（`llm/gateway-config.json`）

```json
"output_budget": {
  "enabled": true,      // 总开关：观测 + 硬筛
  "hard_filter": true,  // 已知天花板不够就跳过（未知不跳）
  "soft_rank": false,   // 可选：已知够用的排最前、未知排最后。默认关，不改既有顺序
  "path": ""            // 空 = llm/out-budget.json
}
```

默认值是**零副作用**的：初始观测库为空时没有任何 `out_max`，不会跳过任何成员。

## 5. 数据文件 `llm/out-budget.json`

```json
{"version": 1,
 "models": {"pollinations-free::openai-fast":
   {"out_max": 1500, "source": "observed",
    "truncations": 1, "ok_max": 0, "ts": 1795521018}}}
```

- `source`：`observed`（运行时实测）> `upstream`（目录公布）> `manual`（配置）
- `set_upstream()` **不覆盖** observed/manual 记录（实测比目录更可信）
- 原子写（tmp + replace），坏文件自动隔离为 `.corrupt-<ts>`
- 上限 500 条，按 `ts` 淘汰

本文件初始已回填 19:01 那次真实观测（1500），不是估算值。

## 6. 可观测性

- `GET /v1/models` → 每个模型新增 `max_output_tokens`（未知为 `null`）
- `GET /status` → 每组新增 `out_limits`；顶层新增 `out_budget` 统计与 `out_budget_limits`
- 控制面板「模型管理」成员行显示 `≤1500 tok` 徽标，悬停可见来源
  （面板直接读 `llm/out-budget.json`，不需与网关共享内存）
- 日志：`out-budget: group::model out_max X -> Y (finish=length, completion=1500, need=8192)`

## 7. 验证

```bash
python tools/selftest_p6_output_budget.py
```

33 项断言，覆盖：观测口径（含「预算用尽不记」防误杀）、天花板回升、
元数据字段提取、持久化/坏文件隔离、缓存截断拦截、
接线级「超预算成员真的没被调用」、soft_rank 排序。

## 8. 生效方式

代码与配置已就位，**重启 LLM 网关后生效**（`llm/start-llm.bat`）。
`/admin/settings` 热更新会同时重建观测库单例（`reset_outb()`）。

## 9. 已知边界

- `/models` 普遍不提供输出上限，因此**新模型首次使用前仍可能有 1 次截断**，
  截断后立即学习并避开；这是「取不到」的现实代价。
- 观测是**保守**的：只认 `completion_tokens` 实测值；若上游对同一模型按 prompt
  动态限额，`out_max` 会取到较小值（宁可少发也不拿半截 JSON）。
- 死局兜底仍可能返回截断内容（所有成员都装不下时），此时调用方会看到
  `finish_reason=length`，并可在重试时命中不同的成员；是否改成显式报错是另一个决策，
  本轮未做。
- TTS / image / video 网关不涉及本机制（无 choices 结构，观测模块不启用）。
