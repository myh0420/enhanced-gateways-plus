# P9：「大纲重生成失败」的完整因果链与修复

> 现象：管线告警「①大纲(按新参数重生成) 重生成未成功，已沿用原大纲：LLM 返回的 JSON 无法解析（原始内容前120字符: 在平安和如意并肩守护青阳城的时刻…）」

## 1. 这不是"模型偶尔不听话"，是四层问题叠在一起

```
agnes-2.5-flash 单次超时只给 30s
        │  60k 字原文 + max_tokens=8192，30s 内不可能生成完
        ▼
网关 fallback 到免费池
        │  指定模型失败后会自动换成员（这是设计行为，本身没错）
        ▼
落到 modelscope 的 opencompass/CompassJudger-1-32B-Instruct
        │  这是「判分模型」，不按指令答题，把 prompt 当素材续写了一篇散文
        │  但它返回 HTTP 200 → 网关认为成功 → 调用方拿到的是一段散文
        ▼
管线 _repair_json 解析失败，重试 3 次
        │  第 1 次把这段散文写进了网关缓存（llm:7be08688…）
        │  第 2、3 次命中缓存 → 字节级完全相同（4529 / 4461 字节）
        ▼
三次都一样 → 判定重生成失败 → 回滚旧大纲
```

三条直接证据：

| 证据 | 位置 | 说明 |
|---|---|---|
| 响应出自判分模型 | `enh_state/cache_llm.json` 里该条 `model=opencompass/CompassJudger-1-32B-Instruct`，`finish_reason=stop`，`completion_tokens=991` | 不是截断，是"完整地答错了" |
| 三次字节级相同 | `outline/outline-gen-fail-attempt{1,2,3}.txt` 均 4529 字节 | 命中缓存，重试是空转 |
| 判分模型是自动同步加进来的 | `llm/gateway-config.json` 的 modelscope 组 18 个成员 | 自动同步拉 `/models` 全量，不做用途区分 |

## 2. 修了什么

### 2.1 网关：非对话模型不进候选池（`is_non_chat_model`）

屏蔽词（子串匹配，大小写不敏感）：

```
judge judger rerank embed classif reward scorer
guard safeguard moderation asr whisper tts ocr detector
text-to-speech speech-to-text  bge- gte- e5- clip-
```

生效点三处，口径一致：

| 位置 | 行为 |
|---|---|
| `build_candidates()` | 不进候选，日志 `skip non-chat model …`（只警告一次） |
| `sync_one_group()` | 自动同步不新增；结果里回 `skipped_non_chat` 列表 |
| `handle_models()` | `/v1/models` 不暴露，客户端无法选中 |

配置可调（`gateway-config.json`）：

```json
"model_filter": {
  "enabled": true,
  "extra": [],                 // 追加屏蔽词
  "allow": ["某模型名片段"]     // 命中则强制放行，优先级最高
}
```

已就地停用两个已混进来的成员，并在成员上写 `disabled_reason`（面板悬停可见）：

- `modelscope::opencompass/CompassJudger-1-32B-Instruct`（判分）
- `unorouter::gpt-oss-safeguard-20b:free`（审核/拦截）

> 刻意**不**按「看起来不擅长写作」去屏蔽（如 SQL-Coder）。判据只有一条：**它是不是对话/指令模型**。名字像但确实能对话的，用 `allow` 放行。

### 2.2 网关：缓存旁路 `X-EG-NoCache: 1`

`CacheLookupMW` 跳过读、`CacheStoreMW` 跳过写。给"拿到不可解析响应要重试"的调用方用。

没有它，重试逻辑在最需要重试的时候恰好失效：**缓存把同一份坏答案原样发回**，字节级一模一样。

### 2.3 管线：重试自动要求绕过缓存

`shuohao-studio-next/webapp/llm.py::_llm_chat`

- `attempt > 0` 的请求加 `X-EG-NoCache: 1`（其它上游忽略该头，无副作用）
- 首轮仍允许命中缓存（保留正常加速）

### 2.4 管线：网关改路由时留痕

`_warn_reroute()` 读 `X-Enhanced-Route-Changed / -Resolved-Model / -Reason`，写到 stderr：

```
[llm:free-llm-gateway] 注意: 请求的 agnes-2.5-flash 被网关改路由 -> opencompass/CompassJudger-1-32B-Instruct（原因 upstream_fallback）
```

以前这种情况排查只能看到「JSON 无法解析」，完全不知道换了模型。

### 2.5 agnes 单次超时 30s → 120s

`llm/gateway-config.json` 的 `agnes.request_timeout_sec`。

30s 对"6 万字原文 + 8192 输出"是不可能的任务，而它正是整条链的起点。管线自己的 `llm_timeout` 是 180s，网关总期限 180s，120s 让 agnes 有足够时间完成，仍给 fallback 留 60s。

想更保守可改回 60/90 —— 这只是一个数字。

## 3. 验证

```
python tools/selftest_p9_junk_models.py        # 24/24
python tools/selftest_p8_upstream_fault.py     # 30/30 回归
python tools/selftest_p7_upstream_signals.py   # 35/35 回归
python tools/selftest_p6_output_budget.py      # 33/33 回归
```

P9 覆盖：屏蔽词正反例（含 `qwen2.5-vl`、`agnes` 不被误判）、`allow`/`extra`/总开关、
`build_candidates` 真的剔掉、`/v1/models` 不暴露、`no_cache` 不读不写、
管线 `_warn_reroute` 安全。

真实配置复核（重启前用离线进程验证）：

```
candidates 266            CompassJudger 在候选里? False
safeguard 在候选里? False  agnes 候选 1 个，timeout -> 120
```

已通过 `/admin/cache {"action":"clear"}` 清掉包含那份散文的坏缓存条目。

## 4. 生效

1. 重启 `llm/start-llm.bat`（新过滤 + 超时 + 缓存旁路要新代码）
2. 重启 shuohao-studio-next 的 webapp（管线侧 `llm.py`）
3. 到任务页点一次「🔄 按新参数重生成大纲」

## 5. 回滚

`_backup_p9/`：`free_llm_gateway.py`、`gateway-config.json`、`middleware.py`、`shuohao-llm.py.bak`。

只关过滤不动代码：`"model_filter": {"enabled": false}`。
