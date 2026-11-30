# 三网关 API 使用示例

> **统一入口：** 三个网关都是本地 HTTP 服务，OpenAI SDK 兼容（LLM）或类 OpenAI 风格（图片/视频）。
> **路径前缀对照表：**

| 网关 | 端口 | 聊天/生成端点 | 健康检查 | 模型列表 |
|---|---|---|---|---|
| **LLM** | 8797 | `POST /v1/chat/completions` | `GET /healthz` | `GET /v1/models` |
| **图片** | 8798 | `POST /v1/images/generations` | `GET /healthz` | `GET /v1/models` |
| **视频** | 8799 | `POST /v1/videos` | `GET /healthz` | `GET /v1/models` |

所有请求 Body 均为 JSON，Content-Type: application/json。

---

## 一、LLM 网关（文本对话）— 端口 8797

### 1. 非流式对话（拿到完整回复再处理）

```bash
curl -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "qwen3.8-27b",
    "messages": [
      {"role": "system", "content": "你是一个专业的小说编辑"},
      {"role": "user",   "content": "帮我润色下面这段："}
    ],
    "temperature": 0.7,
    "max_tokens": 2000
  }'
```

返回（简化）：
```json
{
  "id": "chatcmpl-xxxx",
  "object": "chat.completion",
  "choices": [{"index": 0, "message": {"role": "assistant", "content": "..."}}],
  "_gateway": {"via": "dashscope::qwen3.8-27b::main"}
}
```

### 2. SSE 流式对话（推荐，边写边看）

```bash
curl -X POST http://127.0.0.1:8797/v1/chat/completions \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-2.5-flash",
    "messages": [
      {"role": "user", "content": "用一句话概括三体第一部的核心悬念"}
    ],
    "stream": true
  }'
```

输出是 Server-Sent Events，每个 chunk 形如：
```
data: {"id":"...","choices":[{"delta":{"content":"..."}}]}
```
最后一个 chunk 的 `finish_reason` 为 `"stop"`。

### 3. 常用参数速查

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | string | ❌ | 不填走默认；指定则精确优先匹配，失败自动降级 |
| `messages` | array | ✅ | `[{role:"system"/"user"/"assistant", content:"..."}]` |
| `temperature` | float | ❌ | 随机性，0~2，默认 1.0 |
| `max_tokens` | int | ❌ | 最大输出 token 数 |
| `stream` | bool | ❌ | true 走 SSE，false 等完整结果 |
| `tools` | array | ❌ | 函数调用（tool use）格式，OpenAI schema |
| `tool_choice` | string/object | ❌ | `"auto"` / `"none"` / 具体函数对象 |

### 4. Python 调用（openai SDK 直连）

```python
from openai import OpenAI

client = OpenAI(base_url="http://127.0.0.1:8797/v1", api_key="not-needed")

# 非流式
resp = client.chat.completions.create(
    model="qwen3.8-27b",
    messages=[{"role": "user", "content": "你好，介绍一下你自己"}],
    temperature=0.7,
)
print(resp.choices[0].message.content)

# 流式
for chunk in client.chat.completions.create(
    model="qwen3.8-27b",
    messages=[{"role": "user", "content": "继续"}],
    stream=True,
):
    if chunk.choices[0].delta.content:
        print(chunk.choices[0].delta.content, end="", flush=True)
```

---

## 二、图片网关（文生图 / 图生图）— 端口 8798

### 1. 文生图

```bash
curl -X POST http://127.0.0.1:8798/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-image-2.5-flash",
    "prompt": "一只柴犬坐在樱花树下，温暖阳光，日系插画风",
    "size": "1024x1024",
    "n": 1
  }'
```

响应：
```json
{
  "created": 1731148800,
  "data": [{
    "url": "https://.../output.png",
    "b64_json": "",
    "revised_prompt": ""
  }],
  "saved": [{
    "ok": true,
    "local_path": "<网关根目录>/image/outputs/images/img-20261109-190000-abc123.png",  # 现返回绝对路径
    "local_url": "http://127.0.0.1:8798/files/img-20261109-190000-abc123.png"
  }],
  "_gateway": {"via": "agnes-image::agnes-image-2.5-flash::main", "cost_sec": 13.2}
}
```

### 2. 图生图（单参考图）

```bash
curl -X POST http://127.0.0.1:8798/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-image-2.0-flash",
    "prompt": "把背景换成雪景，保留人物姿态",
    "image": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAA...",
    "strength": 0.75,
    "size": "1024x1024"
  }'
```

> `image` 支持四种形态，**网关会自动归一化为 base64 data URI 再发往上游**：
> - `data:image/...;base64,...`（OpenAI 风格，原样透传）
> - 裸 base64 字符串（自动包成 data URI）
> - 本地绝对路径（Windows 如 `E:/素材/ref.png` 或 `C:\path\to\img.png`，网关读文件后转 base64）
> - http(s) URL（网关下载后转 base64）
>
> 注意：只要请求带了 `image`，网关**只在支持图生图的上游之间调度**，绝不会静默降级到纯文生图；
> 若参考图无法读取/解析，直接返回 `400 invalid_request_error`，不会用别的模型假成功。

### 3. 多参考图生图（Agnes）

Agnes 上游支持传入**多张参考图数组**，模型会综合多图的风格/构图信息生成新图：

```bash
curl -X POST http://127.0.0.1:8798/v1/images/generations \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-image-2.0-flash",
    "prompt": "综合这三张图的风格生成一张新插画",
    "image": [
      "https://example.com/style1.jpg",
      "https://example.com/style2.jpg",
      "https://example.com/style3.jpg"
    ],
    "size": "1024x1024"
  }'
```

混合格式也可以（URL + 本地路径 + base64 混用）：
```json
{
  "image": [
    "data:image/png;base64,iVBORw0K...",
    "E:/素材/ref_a.png",
    "https://example.com/ref_b.jpg"
  ],
  "strength": 0.7
}
```

> ⚠️ **仅 Agnes 组**支持多参考图（配置 `"as_array": true`）。ComfyUI 适配层目前只取第一张。

### 4. 常用参数速查

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | string | ❌ | 默认 `agnes-image-2.5-flash`（2026-11-10 起；此前默认 `cogview-3-flash` 已因 zhipu-image 组禁用而失效）；可用 `agnes-image-2.1/2.0-flash`、`flux` 等 |
| `prompt` | string | ✅ | 英文效果通常更好 |
| `size` | string | ❌ | 像素如 `"1024x1024"`，或按模型支持的档位 |
| `n` | int | ❌ | 生成几张，默认 1（智谱每请求上限不同） |
| `image` / `image_url` | string/array | 条件 | **单张**：string；**多张**：数组 `[url1,url2,...]`（仅 Agnes 支持多参考图） |
| `strength` | float | ❌ | 图生图强度（0~1），默认 0.75，越大越偏离原图 |
| `seed` | int | ❌ | 固定种子可复现结果 |

### 5. Python 调用

```python
from openai import OpenAI

img = OpenAI(base_url="http://127.0.0.1:8798/v1", api_key="not-needed")

# 文生图
r = img.images.generate(
    model="agnes-image-2.5-flash",
    prompt="水墨山水，孤舟，留白",
    size="1024x1024",
)
print(r.data[0].url)       # 远程 URL
print(r.data[0].b64_json)  # base64 内容（如网关配置了返回）

# 单参考图生图
import base64
with open("ref.png", "rb") as f:
    b64 = base64.b64encode(f.read()).decode()

r = img.images.generate(
    model="agnes-image-2.0-flash",
    prompt="换雪景背景",
    image=b64,
    strength=0.7,
    size="1024x1024",
)

# 多参考图生图（仅 Agnes 支持）
r = img.images.generate(
    model="agnes-image-2.0-flash",
    prompt="综合风格生成新图",
    image=[
        "https://example.com/ref1.jpg",
        "https://example.com/ref2.jpg",
    ],
    strength=0.7,
    size="1024x1024",
)
```

---

## 三、视频网关（多模式视频生成）— 端口 8799

### 1. 文生视频（最常用）

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-video-2.5-flash",
    "prompt": "海浪拍打礁石，日落金光，慢动作特写",
    "seconds": "5",
    "size": "720P",
    "aspect_ratio": "16:9"
  }'
```

返回 `202 Accepted`：
```json
{
  "id": "vt_a1b2c3d4e5f6g7h8",
  "object": "video",
  "status": "queued",
  "model": "agnes-video-2.5-flash",
  "group": "agnes-video",
  "created_at": 1731148800
}
```

轮询结果：
```bash
curl http://127.0.0.1:8799/v1/videos/vt_a1b2c3d4e5f6g7h8
# 或用 wait 参数同步等待（最多等 N 秒）：
curl -X POST "http://127.0.0.1:8799/v1/videos?wait=600" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"海浪拍礁石","seconds":"5"}'
```

成功时返回：
```json
{
  "id": "vt_...",
  "status": "completed",
  "model": "agnes-video-2.5-flash",
  "url": "https://.../output.mp4",
  "local_path": "<gateways>/outputs/videos/vid-20261109-190500-xxx.mp4",
  "local_url": "http://127.0.0.1:8799/files/vid-20261109-190500-xxx.mp4",
  "progress": 100
}
```

### 2. 图生视频（mode=reference）

**单张参考图**（最常用）：

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-video-2.5-flash",
    "mode": "reference",
    "prompt": "让水流动，云层缓慢移动，保持画面构图不变",
    "image_url": "https://example.com/reference.jpg",
    "seconds": "5",
    "size": "720P",
    "aspect_ratio": "16:9"
  }'
```

**本地图片路径**：
```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "reference",
    "prompt": "让人物眨眼微笑",
    "image": "E:/素材/ref.png",
    "seconds": "5"
  }'
```

**Base64 内联**：
```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "mode": "reference",
    "prompt": "云卷云舒",
    "image": "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgA...",
    "seconds": "5"
  }'
```

> ⚠️ 只有 Agnes 上游真实支持图生视频；智谱/NovAI/ComfyUI 会静默忽略 image 字段，退回纯文生视频。

### 3. 首尾帧生视频（mode=keyframe）

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-video-2.5-flash",
    "mode": "keyframe",
    "prompt": "从白天平滑过渡到夜晚星空",
    "first_frame": "https://example.com/start.jpg",
    "last_frame":  "https://example.com/end.jpg",
    "seconds": "5",
    "size": "720P"
  }'
```

> 网关会把 `first_frame` / `last_frame` 透传给 Agnes 上游；智谱/NovAI/ComfyUI 不支持此模式，传入会被忽略。实测状态待确认。

### 4. 音频驱动视频（实验性）

部分上游支持根据音频生成或增强视频节奏，网关原样透传 `audio` 字段：

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "model": "agnes-video-2.5-flash",
    "prompt": "人物随着音乐节奏说话",
    "audio": "https://example.com/speech.mp3",
    "seconds": "10",
    "size": "720P"
  }'
```

> `audio` 字段格式同上：URL / base64 / 本地路径均可。但实际能否生效取决于上游模型是否实现音频驱动能力，目前仅 Agnes 有相关文档说明，其他上游大概率忽略。

### 5. 补充参数（可选）

```bash
curl -X POST http://127.0.0.1:8799/v1/videos \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "猫咪在阳光下的沙发上打盹",
    "seconds": "6",
    "seed": 42,
    "negative_prompt": "模糊，低质量，变形"
  }'
```

| 字段 | 类型 | 必填 | 说明 |
|---|---|---|---|
| `model` | string | ❌ | 默认 `cogvideox-flash`；推荐显式指定 `agnes-video-2.5-flash` |
| `prompt` | string | ✅ | 视频内容描述，中文即可 |
| `seconds` | string/int | ❌ | 时长，默认 `"5"`，范围 4–12；智谱固定 5s |
| `size` | string | ❌ | `720P` / `1080P`（1K/2K 部分模型不支持） |
| `aspect_ratio` | string | ❌ | `16:9` / `9:16` / `1:1` |
| `mode` | string | ❌ | `"text"`（默认）/ `"reference"`（图生视频）/ `"keyframe"`（首尾帧） |
| `image` / `image_url` | string | mode=reference | 参考图：base64 / URL / 本地绝对路径 |
| `first_frame` / `last_frame` | string | mode=keyframe | 首尾帧：同 image 三种格式 |
| `audio` | string | ❌ | 音频源：base64 / URL / 本地路径（实验性） |
| `negative_prompt` | string | ❌ | 负向提示词 |
| `seed` | int | ❌ | 随机种子，相同 seed 可复现结果 |

### 6. Python 调用

```python
import requests, time

BASE = "http://127.0.0.1:8799"

def submit_video(prompt, **kwargs):
    r = requests.post(f"{BASE}/v1/videos", json={
        "model": "agnes-video-2.5-flash",
        "prompt": prompt,
        **kwargs
    })
    data = r.json()
    tid = data["id"]
    while True:
        t = requests.get(f"{BASE}/v1/videos/{tid}").json()
        if t["status"] in ("completed", "failed"):
            return t
        time.sleep(15)

# ① 文生视频
result = submit_video("海浪拍打礁石，日落金光")
print(result["local_url"])

# ② 图生视频（URL）
result = submit_video(
    "让水流动云层移动",
    mode="reference",
    image_url="https://example.com/ref.jpg",
    seconds="5",
)
print(result["local_url"])

# ③ 图生视频（本地路径）
result = submit_video(
    "让画中人物眨眼",
    mode="reference",
    image="E:/素材/person.png",
    aspect_ratio="9:16",
)
print(result["local_url"])

# ④ 首尾帧生视频
result = submit_video(
    "从白天过渡到夜晚",
    mode="keyframe",
    first_frame="https://example.com/day.jpg",
    last_frame="https://example.com/night.jpg",
    seed=12345,
)
print(result["local_url"])

# ⑤ 带负向提示词和固定种子
result = submit_video(
    "一只猫坐在窗台上",
    negative_prompt="模糊,变形,多余手指",
    seed=7,
    seconds="8",
    size="1080P",
)
print(result["local_url"])
```

### 7. 长视频编排（`/v1/videos/long`）⭐（新增 2026-11-12）

把单条 4–12s 碎片拼成 30s+ 长片，并保障角色/画风一致。代码在 `video_long.py` / `video_consistency.py`。

```bash
# 最短验证：2 段、每段 5s、硬切（crossfade=0）
curl -X POST http://127.0.0.1:8799/v1/videos/long \
  -H "Content-Type: application/json" \
  -d '{
    "prompt": "古风少女持伞走过石桥，镜头缓慢横移",
    "target_seconds": 10,
    "segment_seconds": 5,
    "model": "agnes-video-2.5-flash",
    "crossfade": 0
  }'
# 返回 {"job_id":"vl_...","status":"queued","segments":2}

# 带角色锚图 + 画风前缀（一致性三件套）
curl -X POST http://127.0.0.1:8799/v1/videos/long \
  -H "Content-Type: application/json" \
  -d '{
    "shots": [
      {"prompt":"沈砚立于崖边，风卷衣袂","seconds":8,"reference_images":["http://127.0.0.1:8799/files/shenyan.png"]},
      {"prompt":"苏泠自林中走来，素玉轻晃","seconds":8,"reference_images":["http://127.0.0.1:8799/files/suling.png"]}
    ],
    "style_prefix": "仙侠水墨，冷青色调，",
    "chain_video": true,
    "crossfade": 0.5
  }'
```

轮询进度 / 拿成片：

```bash
curl "http://127.0.0.1:8799/v1/videos/long?job_id=vl_..."
# 全部段完成 -> final_url 指向 /longvideo/long_<job_id>.mp4
```

> Python 里复用上面的 `submit_video` 模式即可：先 POST `/v1/videos/long` 拿 `job_id`，再轮询 `GET /v1/videos/long?job_id=`。⚠️ 每段都是一次真实生成、建任务即扣费不可逆，先最短验证。

---

## 四、当前可用模型速查

### LLM（8797）— 按组分类

| 组 | 代表性模型 | Key | 额度 |
|---|---|---|---|
| `requesty` | gemma-4-31b-it, nemotron-3-ultra-550b-a55b | env 变量 | 200次/天共享 |
| `agnes` | agnes-2.5-flash, agnes-3.0-flash | env 变量 | 免费无硬限 |
| `kilo` | kilo-auto/free, nemotron-3.5-lightning:free | 免 Key | 200 req/hr/IP |
| `ovhcloud` | Qwen3.8-27B | 免 Key | 无限制 |
| `internai` | intern-s2, Agents-A1 | 免 Key | 无限制 |
| `zhipu` | glm-5.3-flash, glm-5.3-flashx | env 变量 | 免费档有限 |
| `novai` | glm-4.7-flash | env 变量 | 文本+图片 10次/天 |
| `unorouter` | gemini-3.6-flash, qwen3.5-397b-a17b 等 100+ | env 变量 | 每模型 1次/分钟 |

### 图片（8798）

| 组 | 模型 | 特点 |
|---|---|---|
| `zhipu-image` | cogview-3-flash | ⏸️ 当前 `enabled=false`（未启用）；启用后最快约 8s，中文理解好，有水印 |
| `agnes-image` | agnes-image-2.5/2.1/2.0-flash | ✅ 质量高，13-20s，全系支持图生图（2.5/2.1/2.0-flash） |
| `pollinations-image` | flux / turbo | ✅ 免 Key，45s/张限流，质量一般 |
| `unorouter` | dreamshaper, flux.1-schnell, juggernaut-xl 等 30+ | ⚠️ 每模型 60min/张 |
| `local-comfyui` | stable-diffusion-v1-5 | 🟡 本机 ComfyUI，免 Key，需本地已加载模型 |
| `novai-image` | cogview-3-flash | ⏸️ 当前 `enabled=false`（未启用）；启用后智谱换皮，图片带水印，共享智谱图片额度 |

### 视频（8799）

| 组 | 模型 | 文生视频 | 图生视频 | 首尾帧 |
|---|---|---|---|---|
| `agnes-video` | agnes-video-2.5-flash | ✅ | ⚠️ 代码已修复 | ⏳ 待实测 |
| `zhipu-video` | cogvideox-flash | ✅ | ❌ 仅文生 | ❌ |
| `novai-video` | cogvideox-flash | ✅ | ❌ 仅文生 | ❌ |
| `local-comfyui-wan` | wan2.1-vace-local | ✅ | ❌ 忽略 image | ❌ |

---

## 五、故障排查

| 现象 | 原因 / 处理 |
|---|---|
| 返回 429 `rate_limited` | 上游限流，网关会自动冷却切换，稍后重试即可 |
| 返回 429 `insufficient_quota` | 免费额度耗尽，等第二天重置或切付费模型 |
| 返回 503 `queue_full` | 上游推理队列满，网关会自动重试 |
| 视频提交后一直 queued | 免费上游排队正常（Agnes 常 5–10 分钟），用 `wait=N` 同步等待或直接轮询 `/v1/videos/{id}` |
| 图片没落盘，只有 url | 检查 `output_dir` 权限；或查看网关日志末尾下载错误 |
| LLM 全部 429 | 检查各组的每日额度（Requesty 200/天，NovAI 10/天）；用 `/status` 查看各组剩余量 |
