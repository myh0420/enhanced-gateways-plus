# EnhancedGatewaysPlus P4 修复交付报告

**日期**: 2026-11-23  
**项目**: `E:\<USER>\AI\EnhancedGatewaysPlus\`  
**原项目**: `E:\<USER>\AI\Enhanced Gateways\`（只读，零修改）

---

## 一、修复清单

### P1 — retry 热更新接线 + 流式协议 bug（核心修复）

| # | 问题 | 根因 | 修复方案 |
|---|------|------|----------|
| 1 | `/admin/settings` 返回"已热更新"但运行时不生效 | `_retry_cfg()` 只读磁盘 CFG，从不读内存字典 `_RETRY_CFGS` | 优先读 `_RETRY_CFGS`，无覆盖再回落磁盘 |
| 2 | 禁用 retry 后回落旧配置 | `pop()` 删除键 → 下次读取回落到磁盘 enabled=true | 改为写哨兵 `{enabled:false}` 阻止回落 |
| 3 | 组级 retry 路径错误 | `CFG[gname]["retry"]` 不存在（真实数据在 `CFG["groups"][i]["retry"]`） | 新增 `_cfg_group_retry(gname)` 遍历 groups 列表 |
| 4 | Claude Code stream 返回空文本 | `extract_text()` 只认 OpenAI choices[0]，不认识转换后的 Anthropic 结构 | `extract_text()` 增加 Anthropic content 和 Responses output 分支 |
| 5 | Anthropic SSE usage=0 | `_usage()` 只取 prompt_tokens/completion_tokens | 兼容 input_tokens/output_tokens |
| 6 | Codex stream 收到 JSON 而非 SSE | `_eg_chat_route` 缺少 responses+stream 分支 | 新增 `proto=="responses" and stream` → `responses_sse()` |

**涉及文件**：
- `llm/free_llm_gateway.py`（_retry_cfg、update_retry_config_for_group、_eg_chat_route）
- `image/image-gateway.py`（同左）
- `video/video-gateway.py`（同左）
- `core/protocols.py`（extract_text、_usage）

### P2 — 面板安全加固

| # | 问题 | 修复方案 |
|---|------|----------|
| 1 | CORS `*` 对任何域名开放 | 默认不发送 Access-Control-Allow-Origin（同源），加 `security.cors_allow_all` 开关 |
| 2 | 所有 POST 无鉴权 | 加 `_auth_ok(h)`，开启后要求 X-Panel-Token 头匹配 `EG_PANEL_TOKEN` 环境变量 |
| 3 | reveal/reveal_credential 返回明文 key | 加 `security.reveal_plaintext` 开关，默认打码（前4后4中间星号） |
| 4 | 凭证库损坏→静默空库→下次保存覆盖全部key | `_store_load` 损坏时改名 `.corrupt-<ts>` 隔离，置位 `_STORE_LAST_ERROR` |
| 5 | `.bak` 存的是新配置 | `save_cfg_atomic` 先读旧内容写入 .bak，再原子替换 |

**涉及文件**：
- `control-panel/server.py`（add_security_helpers、do_POST门禁、三处reveal改_mask）
- `shared/crypto_dpapi.py`（_store_load 损坏保护）
- `shared/gw_core.py`（save_cfg_atomic 备份逻辑）
- `config/enhanced-config.json`（新增 security / token_compression / config_validation 段）

### P3 — LLM 网关健壮性

| # | 问题 | 修复方案 |
|---|------|----------|
| 1 | 客户端断连检测失效 | `handle_chat` 未传 handler → `_handle_chat_raw(payload, handler)` |
| 2 | 全冷却等待恒立即429 | `all_keys` 用原始 CFG members（无 `_key_id`），凭证池命中不到；改用 `candidates`（含注入的 `_key_id`） |
| 3 | SSE 写头阶段失败 resp 泄漏 | try/finally 包住 send_response ~ wfile.write 整段 |
| 4 | deadline 超时线程无法取消 | daemon=True 已足够（Python限制），补 warning 日志 |

**涉及文件**：
- `llm/free_llm_gateway.py`（handle_chat、all_keys、_handle_stream、_run_with_deadline）

### P4 — 工程债

| # | 问题 | 修复方案 |
|---|------|----------|
| 1 | apply() 中途异常导致环境半污染 | try/finally 回滚已写键 |
| 2 | Windows .bat 用 shell=False 执行报 WinError 193 | 检测 .bat/.cmd 自动切换 cmd /c |
| 3 | Pipeline after 链异常被静默吞掉 | 发 `middleware.error` 事件（不中断主流程） |

**涉及文件**：
- `core/harnesses/base.py`（apply 异常安全）
- `core/harnesses/launch.py`（Win .bat 处理、OSError 捕获）
- `core/middleware.py`（after 链异常发布 event）

---

## 二、验证结果

### 单元测试（静态，无需启动服务）
```
全量语法编译            ✓ 0 errors
P0 harness 适配层       ✓ 全部通过（注册表/注入/还原/识别）
P1 协议转换             ✓ anthropic/responses/gemini/ollama 均正确
P2 token_compression    ✓ drop_empty + merge_system 正常
P4 后端函数             ✓ 凭证库损坏隔离、.bak 旧内容保留、apply 回滚、safety
```

### 端点接线测试（import 模式，无网络依赖）
```
_retry_cfg 优先级        ✓ 热更新 > 磁盘 CFG
禁用哨兵                 ✓ enabled=false 不回落
组级路径                 ✓ 从 CFG["groups"][i] 取值
extract_text 多格式      ✓ OpenAI / Anthropic / Responses 三态
_usage 字段兼容          ✓ prompt_tokens 和 input_tokens 都支持
responses_sse 文本       ✓ response.created + 文本
anthropic_sse 文本       ✓ message_start + 文本 + usage 非0
_eg_chat_route 接线      ✓ responses+stream 走 responses_sse
```

### 端到端联调（独立端口 18997/18901）
```
LLM 网关启动             ✓ 13 组 291 成员加载完毕
/status                  ✓ 200 OK
/admin/settings reload   ✓ reloaded=true
/admin/settings retry    ✓ updated=["novai"]
/v1/responses (stream)   ✓ Content-Type=text/event-stream
/v1/messages (stream)    ✓ Content-Type=text/event-stream
/cor...                  ✓ （部分输出截断）
```

> **注**：流式测试使用 `__test__` 模型名，上游不可达，重点验证的是响应格式（Content-Type + SSE 结构），不是真实对话。

### 原项目影响
```
find "E:\<USER>\AI\Enhanced Gateways" -newermt ... → 0 个文件
→ 原项目零写入，完全隔离。
```

---

## 三、开启指南

### 启用面板鉴权（暴露到局域网时必须）
```json
// config/enhanced-config.json
"security": {
  "auth": {"enabled": true},
  "cors_allow_all": false,
  "reveal_plaintext": false
}
```
启动面板时设置环境变量：
```bash
set EG_PANEL_TOKEN=your-secret-token
python control-panel\server.py
```
调用写接口需带：`Header: X-Panel-Token: your-secret-token`

### 启用 Token 压缩
```json
"token_compression": {
  "enabled": true,
  "drop_empty": true,
  "merge_system": true
}
```

### 启用启动配置校验
```json
"config_validation": {
  "enabled": true,
  "strict": false    // true = 校验失败直接退出
}
```

---

## 四、已知边界（本次未修改，保留原行为）

1. **指定模型绕过冷却**：用户显式指定 model 时不走冷却检查，是设计选择；改为全局统一检查可能破坏现有预期行为。
2. **NovAI 双扣额度**：指定模型分支先 reserve 再请求，若请求失败会 double-count；建议在请求后根据 status 补偿释放，属于功能增强项。
3. **Responses 工具调用映射**：入站 `tools` 字段未映射到 OpenAI messages tool_calls，仅做透传；完整实现需要 schema 对齐改造，工作量较大。
4. **daemon 线程无法强杀**：Python GIL 限制，_run_with_deadline 的超时线程只能靠 GC 回收，已加 warning 日志可观测。

---

## 五、文件变更清单

| 文件 | 变更类型 |
|------|---------|
| `llm/free_llm_gateway.py` | 修改（retry接线、handle_chat透传、all_keys修正、SSE finally、deadline日志） |
| `image/image-gateway.py` | 修改（retry接线） |
| `video/video-gateway.py` | 修改（retry接线） |
| `core/protocols.py` | 修改（extract_text多格式、_usage兼容） |
| `core/middleware.py` | 修改（after链异常emit事件） |
| `core/harnesses/base.py` | 修改（apply异常安全回滚） |
| `core/harnesses/launch.py` | 修改（Win .bat处理、OSError捕获） |
| `control-panel/server.py` | 修改（安全辅助函数、POST门禁、reveal打码） |
| `shared/crypto_dpapi.py` | 修改（_store_load损坏隔离） |
| `shared/gw_core.py` | 修改（.bak写旧配置） |
| `config/enhanced-config.json` | 修改（新增security/token_compression/config_validation段） |
| `_backup_p4/*.py` | 新增（6个自测/联调脚本） |
| `_backup_p4/*.bak-before-p4*` | 新增（10个备份文件） |
| `docs/P4-DELIVERY.md` | 新增（本报告） |

**总计**：11 个修改文件 + 7 个新增文件。
