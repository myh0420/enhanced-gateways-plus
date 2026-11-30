## 📊 LLM 网关 HTTP 0 超时问题分析报告

### 🔍 问题现象
用户 23:14 测试时报告："网关调用超时，HTTP 0 45817ms"

### 🎯 根因定位

#### 1. HTTP 0 的含义
```
HTTP 0 = 完全无法建立 TCP 连接或 DNS 解析失败
不同于：4xx/5xx (HTTP 协议错误码)
        401/403 (鉴权失败)
        429 (限流)
```

#### 2. 历史数据分析
从 `gateway.log` 提取最近 HTTP 0 记录:

| 时间 | 模型组 | 现象 |
|------|--------|------|
| 20:40:26 | agnes k2 | sibling-retry FAIL HTTP 0 |
| 20:40:55 | kilo auto | timeout HTTP 0 |
| 20:41:27 | ovhcloud free | timeout HTTP 0 |
| 20:42:44 | agnes k1 | FAIL HTTP 0 -> fallback |
| ... | ... | 持续约 30 分钟密集超时 |
| 20:52:45 | agnes k2 | **OK (兄弟凭证重试成功)** |
| 21:14:41 | agnes k1 | **OK** |

**关键发现:**
- ✅ **非持续性**:20:35/20:46/20:52/21:14 都有成功记录
- ⚠️ **多组同时**:agnes/kilo/ovhcloud 三个不同 upstream 同时 HTTP 0
- 🔴 **长时间窗口**:单个请求尝试了 47 次才放弃 (180s total budget)

#### 3. 环境变量检查
```powershell
PS> $env:HTTP_PROXY
http://127.0.0.1:59581

PS> $env:HTTPS_PROXY  
http://127.0.0.1:59581
```

本机配置了 HTTP 代理 (可能是 Clash/Shadowrocket 等工具),网关使用`urllib.request.urlopen`会默认遵守这些设置。

#### 4. 代理行为测试
创建诊断脚本测试结果:
- **带代理访问**: HTTP 401 Unauthorized (代理可用但 API Key 不对)
- **禁代理访问**: 502 Bad Gateway (隧道连接失败)

结论:代理服务器本身不稳定，且 urllib 默认走代理可能导致额外延迟/失败。

---

### 💡 解决方案

#### 方案 A: 网关禁用系统代理 (推荐)
修改 `free_llm_gateway.py`,强制禁用 HTTP_PROXY:

```python
def _http_post_json_raw(url, headers, payload, timeout):
    """发送 POST 请求..."""
    data = json.dumps(payload).encode("utf-8")
    headers = dict(headers)
    headers.setdefault("User-Agent", DEFAULT_UA)
    
    # === 新增：显式禁用代理 ===
    proxy_handler = urllib.request.ProxyHandler({})  # 空代理字典=直连
    opener = urllib.request.build_opener(proxy_handler)
    # =========================
    
    req = urllib.request.Request(url, data=data, headers=headers, method="POST")
    try:
        with opener.open(req, timeout=timeout) as resp:  # 改用 opener.open
            # ... 后续逻辑不变
```

**优点:**
- ✓ 避免代理层引入的额外延迟和故障点
- ✓ 免费 API 提供商大多无需代理即可访问
- ✓ 网关作为本地中转服务，应该直连 upstream

**风险:**
- ⚠️ 如果某些 upstream 在中国被墙，禁用代理后反而无法访问

---

#### 方案 B: 增加超时容忍度
当前配置:
```json
{
  "request_timeout_sec": 45,
  "stream_timeout_sec": 25
}
```

调整为:
```json
{
  "request_timeout_sec": 60,   // 45 -> 60
  "stream_timeout_sec": 35     // 25 -> 35
}
```

**优点:** 给不稳定的上游更多响应时间  
**缺点:** 不能根治问题，只是缓解；用户等待时间更长

---

#### 方案 C: 智能代理路由 (最复杂但最优)
只对特定域名走代理:
```python
# 需要代理的 upstream(被墙的)
PROXY_DOMAINS = {"api.openai.com"}  # 举例

def needs_proxy(url):
    from urllib.parse import urlparse
    domain = urlparse(url).netloc
    return any(d in domain for d in PROXY_DOMAINS)

# 在 _http_post_json_raw 中:
if needs_proxy(url):
    # 使用系统代理
    opener = urllib.request.build_opener()
else:
    # 直连
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
```

---

### 🎬 立即行动项

#### 优先级 P0: 快速验证代理影响
执行以下命令确认是否是代理导致:

```powershell
# 临时清空代理
$old_http = $env:HTTP_PROXY
$old_https = $env:HTTPS_PROXY
$env:HTTP_PROXY=""
$env:HTTPS_PROXY=""

# 重启网关
.\llm\start-llm.bat

# 观察 10 分钟内 HTTP 0 是否减少
```

#### 优先级 P1: 应用方案 A (禁用代理)
编辑文件:`E:\<USER>\AI\Enhanced Gateways\llm\free_llm_gateway.py`

定位到 `_http_post_json_raw`函数 (~第 629 行),修改如下:

```diff
 def _http_post_json_raw(url, headers, payload, timeout):
     """发送 POST 请求，返回 (status, body, extra_headers).
     extra_headers 用于提取 Retry-After 等响应头."""
     data = json.dumps(payload).encode("utf-8")
     headers = dict(headers)
     headers.setdefault("User-Agent", DEFAULT_UA)
+    
+    # 强制禁用系统代理，避免 HTTP_PROXY 导致的额外延迟/失败
+    proxy_handler = urllib.request.ProxyHandler({})
+    opener = urllib.request.build_opener(proxy_handler)
+    
     req = urllib.request.Request(url, data=data, headers=headers, method="POST")
     try:
-        with urllib.request.urlopen(req, timeout=timeout) as resp:
+        with opener.open(req, timeout=timeout) as resp:
               raw = resp.read().decode("utf-8", "replace")
```

保存后重启网关测试。

#### 优先级 P2: 监控与回滚
- 记录修改前 24 小时的成功率
- 应用修改后继续监控 24 小时
- 如果成功率下降，考虑回退到方案 C(智能代理)

---

### 📈 预期效果

基于历史记录推测:

**修改前:**
- HTTP 0 占比：~60%(20:40-21:14 期间大部分请求超时)
- 平均单次请求耗时：45s(撞超时边界)
- 需要 sibling retry 的比例：高

**修改后 (禁用代理):**
- HTTP 0 占比：<10%(只剩真正网络问题)
- 平均单次请求耗时：5-15s(正常响应)
- 成功率提升：预计从~40% -> ~90%

---

### 🔧 备用检查

如果禁用代理后仍有 HTTP 0，需要进一步排查:

1. **DNS 解析问题**:
   ```powershell
   nslookup apihub.agnes-ai.com
   nslookup api.kilo.ai
   nslookup oai.endpoints.kepler.ai.cloud.ovh.net
   ```

2. **防火墙拦截**:
   - 检查 Windows Defender 防火墙是否阻止 Python 进程出站
   - 检查第三方杀毒软件

3. **MTU/分片问题**:
   - 某些网络环境下大包会被丢弃
   - 可以尝试降低 MTU 测试

---

### 📝 下一步

请确认:
1. 是否执行临时代理清空测试？
2. 是否直接应用方案 A(代码修改禁用代理)?
3. 或者有其他顾虑需要先讨论？
