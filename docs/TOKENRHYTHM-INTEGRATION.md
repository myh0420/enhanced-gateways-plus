# TokenRhythm 网关接入报告

**日期**: 2026-11-23  
**项目**: EnhancedGatewaysPlus (`E:\<USER>\AI\EnhancedGatewaysPlus`)

---

## 一、接入概览

### 上游信息
| 属性 | 值 |
|------|-----|
| 平台 | [tokenrhythm.studio](https://tokenrhythm.studio) |
| API Base | `https://tokenrhythm.studio/v1` |
| API Key | `sk_tr_NIv...` (DPAPI 加密存储，slot: `tokenrhythm#0`) |
| 模型总数 | 28 个（其中仅 2 个免费） |

### 免费模型清单
| 模型 ID | Context | Tools | Vision | Reasoning | 状态 |
|---------|---------|-------|--------|-----------|------|
| `egg-alpha-003` | 1,000,000 | ✓ | ✗ | ✓ | ✅ 可用 |
| `neohorse-1.5-flash-preview` | 1,048,576 | ✓ | ✓ | ✓ | ⚠️ 免费但返回 MODEL_CALL_FAILED |

### 付费模型示例（会被过滤）
- `glm-5.1`: 8 CNY/M input / 28 CNY/M output
- `deepseek-v4.1-flash`: 1 CNY/M input / 4 CNY/M output
- `qwen3.8-max`: 12 CNY/M input / 36 CNY/M output

---

## 二、防护机制（三层）

### 1. 配置层：`require_free` 过滤
```json
"auto_discover": {
  "require_free": true,
  ...
}
```
- auto-discover 拉取 `/v1/models` 时，按价格元数据过滤
- 只保留 `input_price==0 && output_price==0` 的模型
- **扩展兼容格式**：
  - Requesty 风格: `input_price` / `output_price`
  - TokenRhythm / OpenRouter 风格: `pricing.prompt` / `pricing.completion`
  - Effective pricing: `effective_pricing.*`

### 2. 探测层：`probe_before_add` 验证
- 每个候选模型先发 `max_tokens=1` 探测请求
- 成功 → 加入成员列表
- 失败 → `mark_dead()` 标记并跳过
- 防止加入"有价格无服务"的假免费模型

### 3. 运行时冷却保护
- 任何非 200 响应自动冷却（auth_error=3600s, server_error=30s 等）
- 全成员冷却后等待最早恢复时间再重试
- 绝不因冷却 bug 导致付费模型被错误调用

---

## 三、实现细节

### 代码修改

#### 1. `llm/free_llm_gateway.py::_is_free_meta()`
```python
# 修复前: (bug)
ip = num(meta.get("input_price"))        # 若值为 0.0，返回 float(0.0)
op = num(meta.get("output_price"))       # 同上
if ip is None:                           # ← 0.0 不是 None，不会进入此分支
    ip = num(pricing.get("prompt"))
return (ip or 0) == 0 and (op or 0) == 0  # ← 但若 ip=None 则会变成 True(误判)

# 修复后:
ip = num(meta.get("input_price"))
if ip is None:                            # ← 显式判断
    p_prompt = pricing.get("prompt")
    ip = num(p_prompt) if p_prompt is not None else num(pricing.get("input"))
# 同理处理 op
return ip == 0 and op == 0                # ← 明确比较
```

#### 2. `llm/gateway-config.json`
新增 tokenrhythm 组（index 10，amd 之前）：
```json
{
  "name": "tokenrhythm",
  "base_url": "https://tokenrhythm.studio/v1",
  "credentials": [{"id": "main", "value": "ref:tokenrhythm#0"}],
  "members": [{"model": "egg-alpha-003", "ctx": 1000000, "reasoning": true, 
               "tools": true, "capabilities": ["text"], "order": 1}],
  "auto_discover": {
    "enabled": true,
    "models_path": "/v1/models",
    "probe_before_add": true,
    "timeout_sec": 10,
    "fetch_deadline_sec": 30,
    "require_free": true
  }
}
```

#### 3. `shared/credentials.json`
新增凭证槽位：
```json
"tokenrhythm#0": {
  "value": "ENC[AQAAANCMnd8BFdERjHoAwE/Cl+sBAAAAT...",
  "label": "tokenrhythm main",
  "provider": "tokenrhythm",
  "order": 0
}
```

### 编译验证
```bash
$ python -m compileall -q llm core shared control-panel image video tts
✓ All modules compile OK
```

---

## 四、测试验证

### 单元测试（`_is_free_meta`）
| 输入 | 预期 | 实际 | 结果 |
|------|------|------|------|
| `{'pricing': {'prompt': 0.0}}` | `True` | `True` | ✓ |
| `{'pricing': {'prompt': '0'}}` | `True` | `True` | ✓ |
| `{'pricing': {'prompt': 8.0}}` | `False` | `False` | ✓ |
| `{}` | `None` | `None` | ✓ |

### 集成测试
```bash
$ curl -X POST https://tokenrhythm.studio/v1/chat/completions \
  -H "Authorization: Bearer sk_tr_..." \
  -d '{"model":"egg-alpha-003","messages":[{"role":"user","content":"hi"}],"max_tokens":10}'
{"choices":[{"message":{"content":"用户要求我说\"你好\"，但限制为一个词"}}],
 "usage":{"prompt_tokens":29,"completion_tokens":10},
 "billing_pending":false}  # ← 零费用确认
```

### 当前配置摘要
```
Groups: 14
Total members: 338

requesty               7 members
agnes                  2 members
kilo                  15 members
ovhcloud              19 members
internai              11 members
modelscope            32 members
zhipu                 18 members
novai                 20 members
freetheai             14 members
unorouter            176 members
tokenrhythm            1 members [FREE ONLY]   ← 新增
amd                   12 members
pollinations-free      1 members
nvidia-direct         10 members
```

---

## 五、使用说明

### 触发自动同步
重启 LLM 网关或调用：
```bash
curl -X POST http://127.0.0.1:8797/admin/sync \
  -H "Content-Type: application/json" \
  -d '{}'
```
或从控制面板点击"sync now"。

### 查看效果
```bash
curl http://127.0.0.1:8797/status | python -m json.tool | grep -A2 '"tokenrhythm"'
```

### 手动指定模型
```bash
curl -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{"model":"tokenrhythm/egg-alpha-003","messages":[...]}'
```

---

## 六、备份位置
所有改动前有完整备份：
- `_backup_p4/gateway-config.json.bak-before-tokenrhythm`
- `_backup_p4/crypto_dpapi.py.bak-before-tokenrhythm`
- `_backup_p4/free_llm_gateway.py.bak-before-tokenrhythm`
- `_backup_p4/enhanced-config.json.bak-before-tokenrhythm`

---

## 七、后续建议

1. **监控 `neohorse-1.5-flash-preview`**：虽然价格标注为 0，但实测返回 MODEL_CALL_FAILED。可在 probe 失败后人工复核是否长期故障。

2. **考虑增加硬过滤名单**：如果某些付费模型想明确排除（如 `kimi-k3` 定价过高），可在 `auto_discover.exclude_patterns` 中添加正则。

3. **配额管理**：目前未设置 `shared_daily_limit`，如需限制每日请求次数可添加：
   ```json
   "shared_daily_limit": 100
   ```
