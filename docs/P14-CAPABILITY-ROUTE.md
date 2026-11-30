# P14 · 按输出需求自动选模型（auto 能力路由）

> 解决：调用方不该知道网关里有哪些模型、各自输出上限。
> 它只声明「我要输出多少 token」，网关挑一个装得下且可用的模型。

## 1. 起因

2026-11-27 大纲生成再次失败：`缺 episodes 数组`。三次响应都是半截 JSON，
断在 `beats[4]`，`episodes`（排在 JSON 末位）从没轮到。

链路定位：

| 环节 | 事实 |
|---|---|
| 网关 `/models` | 272 个模型，各带 `max_output_tokens`；agnes-2.5-flash = **4096**，但池里有大量 65536/131072/262144 |
| 调用方配置 | `models.json` 的 `free-llm-gateway` profile 写死 `model_id=agnes-2.5-flash` |
| 调用方请求 | `creative.py:_outline_token_budget(10集)=16192`，远超 4096 |
| 网关路由 | P6 硬筛在**点名精确匹配之后**，点名分支绕过输出预算检查直接发给 agnes → 必然截断 |
| 重试 | 3 次 + `X-EG-NoCache` 全无效：不是缓存问题，是模型物理装不下 |

**结论**：既是网关 bug（点名分支绕过 P6），也是架构问题——选模型本就是网关的活，
不该让调用方查 `/models`、比对 out_max、自己挑。

## 2. 机制

新增 `shared/capability_route.py`（纯函数，无副作用），在候选池构建后、
点名分支之前插入决策。两种入口：

### 2.1 auto 别名（推荐，调用方零感知）
调用方传 `model=auto`（或 `auto:long` / `none` / `default` / 空）：
- 跳过点名精确匹配，按 `max_tokens` 从候选池挑 `out_max >= need` 的成员；
- 排序：**fit(够) > unknown(未观测，放行) > too_small(已知不够，垫底)**；
- 组内保持原顺序（含 round-robin 打乱），同档内仍有轮询随机性，不总撞同一上游。

### 2.2 点名装不下时安全降级（双保险）
调用方仍点名具体模型（如 agnes-2.5-flash）但 `need > 它的 out_max`：
- 不再硬发导致截断，自动降级到能力重排后的 fallback 链；
- 点名且装得下时**完全不动候选池**，行为逐字不变（零副作用）。

### 2.3 死局明确报错
若所有成员 `out_max` 已知且都 < need（无人能一次承接），返回
`413 output_budget_deadlock` + `max_known_out`，调用方可 failover 或走上层续写拼接，
不再静默拿到半截 JSON 骗自己解析失败。有 unknown 成员时不算死局（放行，由 P6 观测校准）。

## 3. 改动清单

| 文件 | 改动 |
|---|---|
| `shared/capability_route.py` | 新建：`is_auto()` / `plan()`，别名识别 + 适配度排序 + 死局判定 |
| `llm/free_llm_gateway.py` | import + 非流式 `_handle_chat_raw` 点名分支前插入决策；流式 `_handle_stream` 同步重排 |
| `shuohao-studio-next/config/models.json` | `free-llm-gateway.llm.model_id`: `agnes-2.5-flash` → `auto`（agnes 直连 profile 保留作对照） |
| `tools/selftest_p14_capability_route.py` | 新建：40 项纯函数自测 |

备份：`_backup_auto_20261127-144923/`（改前三个文件）。

## 4. 验证

**自测**：`python tools/selftest_p14_capability_route.py` → PASS=40 FAIL=0
（别名识别 / auto 排序 / 点名零副作用 / 降级 / 死局 / 未知成员 / 边界 / 8192 与 16192 均选中）。

**真实链路**（重启 8797 后，PID 19128）：
- `model=auto, max_tokens=16192` → 选中 `nvidia/nemotron-3-ultra-550b-a55b`（out_max 65536），
  `finish_reason=stop`，完整 JSON 解析 OK，episodes=10 / beats=10，43.5s。
- `model=agnes-2.5-flash, max_tokens=16192` → 日志 `reason=output_budget_downgrade`，
  降到 `deepseek-v3.2:free`（out_max 128000），不再硬发 agnes。
- 网关日志：`capability-route: requested=auto need=16192 ... (fit=265)`。

## 5. 边界与后续

- **续写拼接（分段+合并）未做**：本次按用户选择先验证 auto 路由。仅当所有模型都
  装不下（死局）或需要突破单模型上限时才需要；契约需单独设计（`X-EG-Long-Output`、
  轮数/时限护栏、内容边界拼接）。死局当前明确 413，不再静默截断。
- `out_max` 有 unknown（上游没公布也没观测到）时放行，靠 P6 运行时观测逐步校准；
  少数上游公布的超高值（如 943718）可能虚高，首次仍可能截断，观测会修正。
- 流式路径无 P6 硬筛，too_small 仅垫底不剔除（best-effort，与死局兜底同口径）。
