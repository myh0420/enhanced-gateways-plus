# P15 长输出续写拼接（网关侧分段 + 合并）

> 2026-11-27。解决"所有模型都装不下 max_tokens（死局）"或"必须一次拿回超长结构化输出"时，
> 网关把半截 JSON 丢给调用方解析失败的问题。**默认关闭，零副作用**。

## 一句话

调用方只声明"我要长输出"（一个头），网关自己分段生成、合并后一次 200 返回。
调用方不需要知道网关有哪些模型、各自 out_max 多少、当前谁可用。

## 与 P14 的分工

| | P14 能力路由 | P15 续写拼接 |
|---|---|---|
| 触发 | `model=auto` 或点名模型装不下 | 显式 `X-EG-Long-Output: 1` |
| 做法 | 从候选池挑一个 out_max 装得下的模型，一次出 | 没有/不愿一次出时，多轮小预算生成再拼接 |
| 死局 | 返回 413 `output_budget_deadlock` | 开启 P15 后由网关分段兜底，不再 413 |
| 关系 | 首选（一次出最稳） | 兜底（P14 挑不到装得下的时候才需要） |

**优先级**：能用 P14 一次出就用一次出；真装不下或调用方明确要超长输出时，用 P15。

## 契约

### 请求头

| 头 | 值 | 说明 |
|---|---|---|
| `X-EG-Long-Output` | `1`/`true`/`yes`/`on` | 开启。`0`/`false`/缺省 = 关闭（行为完全不变） |
| `X-EG-Long-Max-Rounds` | 1~20，默认 6 | 最多续写几轮 |
| `X-EG-Long-Max-Seconds` | 30~3600，默认 600 | 整条拼接的总时限 |
| `X-EG-Long-Cap` | 256~262144，默认 32768 | 单轮 token 预算硬上限 |
| `X-EG-Long-Safety` | 0~4096，默认 128 | 单轮预算相对 out_max 的留白 |
| `X-EG-Long-JSON-Hint` | `0` 关闭，默认开 | 续写指令里是否加 JSON 断点提示 |

### 请求体等价字段（头优先）

```json
{"long_output": true}
```
或
```json
{"long_output": {"max_rounds": 8, "max_seconds": 600, "cap": 4096, "safety": 128}}
```

### 响应

成功 200，标准 OpenAI chat 响应结构，额外带：

- 响应头 `X-EG-Long-Output: rounds=N;tokens=M;merged=1`
- 响应体顶层 `_eg_long` 元数据：
  ```json
  {"rounds": 3, "budget": 4096, "requested_tokens": 16192,
   "completion_tokens": 12000, "merged": true, "complete": true,
   "restarts": 0, "elapsed_ms": 45000, "served_by": "group::model"}
  ```
  - `complete=true` 表示最后一轮自然收尾（非 length 截断）
  - `restarts` = 检测到模型从头重写前文并中止的次数
- `usage` = 各轮累加（prompt/completion/total 均求和）

失败：首轮就失败则原样透传上游错误；全部内容为空则 502 `long_output_empty`。

## 处理流程

1. 解析契约（仅 OpenAI 非流式路径；流式/其他协议走原路径，避免混淆 SSE 语义）
2. 强制 `no_cache`（中间截断绝不入缓存）
3. 按候选池最大 out_max 定单轮预算 = `min(need, clamp(max_out - safety, floor, cap))`
4. 循环：
   - 用正常 chat 请求发一轮（`max_tokens` = 单轮预算）
   - **reasoning 吃光预算导致 content 空** → 自动放大预算重试同一轮（上限不超过候选池最大 out_max）
   - `finish_reason=length` 且有内容 → 把已生成文本作为 assistant 消息回填 + 续写指令 → 下一轮
   - 检测模型是否从头重写前文（连续 2 次）→ 中止，避免拼接出重复垃圾
   - 轮数/时限/自然收尾 → 结束
5. 字符串拼接所有轮 content，usage 累加，一次 200 返回

## 调用方怎么开

`shuohao-studio-next/webapp/config.json`：

```json
{
  "llm_long_output": true,
  "llm_long_timeout": 600,
  "llm_long_max_rounds": 8,
  "llm_long_max_seconds": 600
}
```

`_llm_chat` 读到 `llm_long_output=true` 后：
- 给请求加 `X-EG-Long-Output: 1` 及可选参数头
- 单次超时从 180s 放宽到 `llm_long_timeout`（默认 600s）
- 总预算相应放宽
- 非 8797 的上游会忽略这些头，行为不变

**零副作用**：不开 `llm_long_output` 时，调用方和网关的所有数值、请求、响应与旧逻辑逐字一致。

## 改动文件

- 新建 `shared/continuation.py`（契约解析/预算/续写消息/内容提取/usage 累加/响应合并，纯函数）
- 改 `llm/free_llm_gateway.py`：import、`_continuation_run` 执行器、`_eg_invoke` 分流、`_eg_chat_route` 解析与响应头
- 改 `shuohao-studio-next/webapp/llm.py`：可选开关 + 超时放宽
- 自测 `tools/selftest_p15_continuation.py`（64 项）、`tools/selftest_p15_rounds_mock.py`（24 项）
- 备份 `_backup_p15_20261127-150040/`

## 验证

- 自测 88/88 通过（含多轮拼接、reasoning 放大、重启检测、轮数截断、首轮失败）
- 真实链路：`X-EG-Long-Output:1` + 小 cap → 200，完整 JSON、episodes=8、usage 累加、响应头 `rounds=1;merged=1`；reasoning 空内容场景验证放大重试生效
- 零副作用：不带开关的普通请求无 `X-EG-Long-Output` 头、无 `_eg_long` 字段

## 边界与注意

- 免费池模型普遍不严格遵守 `max_tokens`（实测 pollinations 单轮预算 256 却输出 1425 token），
  所以真实链路很难稳定触发多轮；多轮逻辑用 mock 自测做了确定性验证。
- 续写指令要求模型"从断点接着写、不加围栏、不重复"，但模型不保证 100% 遵守；
  `complete=false` / `restarts>0` 时调用方应校验 JSON 结构。
- 单轮预算再小也受限于 `X-EG-Long-Cap` 下限 256；要更多轮请调低需要或调大 max_rounds。
