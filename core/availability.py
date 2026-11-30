# -*- coding: utf-8 -*-
"""
availability -- 统一的「停用标识」判断 (Single Source of Truth)

背景
----
配置里组 (group) 与成员 (member) 都可以带 ``enabled`` 字段:

* ``enabled: false``  -> 停用, 绝不能把请求发过去 (常见于巡检判定失效 / 变收费 / 下线)
* 缺省 / ``enabled: true`` -> 启用

运行时巡检 (run_health_check) 会动态把成员写成 ``enabled=false`` 并附
``disabled_reason`` / ``disabled_at``; ``no_auto_enable`` 则是「禁止自动恢复」
的元数据, 本身不是停用标识。

以前各网关散落着 ``obj.get("enabled") is False`` 这种严格判断, 带来两个问题:

1. **判断点不一致**: build_candidates 过滤了两级, 但 /v1/models、/status
   漏了组级甚至完全没过滤 -> 对外列出大量根本调不到的「幽灵模型」。
2. **值类型脆弱**: 手写成 ``0`` / ``"false"`` / ``"no"`` 时 ``is False`` 不成立,
   停用失效, 请求会真的打到已停用或按量计费的模型上。

约定
----
* **缺省视为启用** (保持与原有行为兼容)。
* 只有明确表达「停用」的值才判为停用; 兼容常见的手写写法。
* 所有「能不能被调用 / 该不该对外暴露」的判断都必须走这里,
  保证路由表、模型列表、状态统计三者永远一致。
"""
from __future__ import annotations

# 字符串形式的停用值 (大小写/空白不敏感)
_STR_DISABLED = frozenset(("false", "no", "off", "disabled", "0", "none"))


def is_disabled(obj):
    """组或成员是否明确停用。非 dict / 缺省 / None 一律视为启用。"""
    if not isinstance(obj, dict):
        return False
    if "enabled" not in obj:
        return False
    v = obj["enabled"]
    if v is False:                      # JSON false -> Python False (最常见)
        return True
    if v is None:                       # 显式 null == 没写, 视为启用
        return False
    if isinstance(v, str):
        return v.strip().lower() in _STR_DISABLED
    if isinstance(v, bool):             # True
        return False
    if isinstance(v, (int, float)):
        return v == 0
    return False


def is_enabled(obj):
    """is_disabled 的反面, 便于写 `if EG.is_enabled(g):`。"""
    return not is_disabled(obj)


def active_groups(groups):
    """只产出启用的组。"""
    for g in groups or []:
        if not is_disabled(g):
            yield g


def active_members(group):
    """只产出组内启用的成员 (假定组本身已启用)。

    若组声明了 ``accept_capabilities`` (非空列表), 则只保留「能力标签与之一
    定有交集」的成员 —— 实现「模型能干什么任务」的同步元数据过滤 (A2)。
    能力标签由成员自带 ``capabilities`` 字段提供, 缺失时按模型名启发式推导
    (derive_capabilities), 保证手动维护组也能被正确过滤。
    """
    accept = group.get("accept_capabilities")
    accept_set = set(accept) if isinstance(accept, (list, tuple)) and accept else None
    for m in (group or {}).get("members", []) or []:
        if is_disabled(m):
            continue
        if accept_set is not None:
            caps = m.get("capabilities") or derive_capabilities(m.get("model", ""))
            if not (set(caps) & accept_set):
                continue
        yield m


def iter_active(groups):
    """产出 (group, member) 对: 组启用 且 成员启用。

    这是「真实可调用集合」的唯一定义, 供 /v1/models 与 /status 复用,
    避免它们与 build_candidates 各写一套过滤而漂移。
    """
    for g in active_groups(groups):
        for m in active_members(g):
            yield g, m


def callable_model_ids(groups):
    """真实可调用的模型 ID 集合 (调试/自检用)。"""
    return {m.get("model") for _g, m in iter_active(groups)
            if m.get("model")}


# 任务类型推导用的关键词 (模型名启发式, 覆盖常见免费/开源模型命名)
_IMG_KW = ("image", "img", "paint", "draw", "dall", "flux", "cogview", "sdxl",
           "stable-diffusion", "stable", "midjourney", "imagen", "seedream",
           "janus", "vision", "visual", "pic", "photo")
_VID_KW = ("video", "animate", "movie", "kling", "wan", "hailuo", "sora",
           "veo", "runway", "luma")
_AUD_KW = ("tts", "audio", "speech", "voice", "music", "sound", "whisper",
           "eleven", "suno")
# 命中这些关键词的模型视为「可对话的语言模型」, 即便也能生图/生视频也保留 text 能力
_TEXT_KW = ("gpt", "claude", "qwen", "deepseek", "llama", "glm", "gemini",
           "chat", "instruct", "mistral", "doubao", "hunyuan", "ernie", "kimi",
           "moonshot", "phi", "gemma", "command", "turbo", "nexus", "yi-",
           "baichuan", "abab", "minimax", "grok", "spark", "chatglm")


def derive_capabilities(model, meta=None):
    """由模型名(及可选上游 meta)推导该模型能执行的任务类型。

    返回有序去重列表, 元素取自 ``{"text","image","video","audio"}``。
    这是 A2「同步模型能干什么任务」的启发式落地: 同步/发现阶段写进
    member.capabilities, 运行时若缺失也在此兜底推导, 供 active_members 过滤
    与 /v1/models 展示共用。

    规则:
      * 上游 meta 显式声明 capabilities/task_type/modalities 优先;
      * 模型名含图像/视频/音频关键词则追加对应能力;
      * 纯生成模型(仅命中 img/vid/aud 且不像对话模型)不加 text,
        其余(含未知)默认带 text(LM 网关主任务)。

    例: "flux.1-schnell" -> ["image"]; "gemini-2.5-flash" -> ["text"];
        "cogview-3-flash" -> ["image"]; "kling-v1" -> ["video"]。
    """
    name = (model or "").lower()
    caps = []
    if isinstance(meta, dict):
        ex = meta.get("capabilities") or meta.get("task_type") or meta.get("modalities")
        if ex:
            for t in (ex if isinstance(ex, (list, tuple)) else [ex]):
                t = str(t).lower().strip()
                if t in ("text", "image", "video", "audio") and t not in caps:
                    caps.append(t)
    if any(k in name for k in _IMG_KW) and "image" not in caps:
        caps.append("image")
    if any(k in name for k in _VID_KW) and "video" not in caps:
        caps.append("video")
    if any(k in name for k in _AUD_KW) and "audio" not in caps:
        caps.append("audio")
    # 纯生成模型(只生图/视频/音频且不像对话模型)不再追加 text; 其余默认可对话
    is_pure_gen = bool(caps) and "text" not in caps and not any(
        k in name for k in _TEXT_KW)
    if "text" not in caps and not is_pure_gen:
        caps.append("text")
    if not caps:
        caps.append("text")
    return caps
