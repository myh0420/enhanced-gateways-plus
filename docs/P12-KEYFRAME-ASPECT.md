# P12：关键帧模式不再上报 aspect_ratio（2026-11-27）

> 2026-11-27 追加 P13 修复：显式 `mode=keyframe` 时 `image` / `image_url` 不再丢失（见文末「P13 补充」）。

## 症状

视频网关调 `agnes-video-2.5-flash` 做图生视频时连续失败：

```
HTTP 400 invalid_request
keyframe mode cannot set aspect_ratio; output follows the input image
{"param":"aspect_ratio"}
```

随后两次换 key 重试同样 400（参数没变）；第三次因为两把 key 都被
`invalid_request` 冷却 60 秒，网关在 0 秒内直接失败，连上游都没碰到。

## 根因

`video/video-gateway.py::normalize_video_params()` 里：

1. 第 280–301 行**无条件**生成 `aspect_ratio`（`size` 像素推导 / 请求值 / 默认 `16:9`）；
   调用方 `provider_gen.py` 每次都会带 `aspect_ratio`。
2. 第 303–343 行之后才根据 `image` / `first_frame` 推断出 `mode=keyframe`。
3. 模式互斥清理只处理了图片字段之间的冲突，**没有清掉 `aspect_ratio`**。

Agnes 的规则：关键帧模式画幅跟随输入图，不允许显式传比例。

## 改动（只改视频网关）

| 文件 | 改动 |
|---|---|
| `video/video-gateway.py` | 在 `normalize_video_params()` 中，`gw_core.apply_request_overrides()` **之后**增加：当 `_mode == "keyframe"` 且所属组/成员开启 `keyframe_drop_aspect_ratio` 时，`out.pop("aspect_ratio")`。放在覆写之后是为了连配置里 `set` 进来的比例也兜住 |
| `video/video-config.json` | 顶层新增说明字段；`agnes-video` 组新增 `"keyframe_drop_aspect_ratio": true` |

- `text` / `reference` 模式行为完全不变；
- 未开启该开关的组行为完全不变（其他厂商零影响）；
- `size` 仍照常传，只剥比例字段；
- 调用方无需改动，网关替它剥。

## 验证

`tools/selftest_p12_keyframe_aspect.py` **26/26**（显式/推断 keyframe、首尾帧、text 保留、
reference 保留、其他组零影响、像素写法、覆写注入兜底、成员级开关、真实配置只开 agnes-video，
以及 P13 补充的显式模式图片保留与互斥清理）；
回归 P11 35/35、P10 62/62、P9 24、P8 30、P7 35、P6 33。

真实链路：原报错的 `aspect_ratio` 400 已消失（上游改报下一条参数问题，见「另见」），
说明修复生效。

## 另见（本次未改，单独列出）

1. ~~**显式 `mode=keyframe` + `image` 时 image 会被丢**~~ **已修（P13，见下）**。
2. **直连 Agnes 的脚本** `resume_videos.py` / `generate-video.py` / `auto_video_retry_v2.py`
   仍自己带 `aspect_ratio` + 图，不经网关，同样会 400。要修需改脚本侧。
3. `invalid_request` 默认冷却 60 秒，导致同一参数错误连续发生时第三请求直接无 key 可用。
   这是设计上的降噪，不是 bug；参数修好后不再触发。

## P13 补充：显式关键帧模式的图片不再丢失

**症状**：显式传 `mode:"keyframe"` + `image` 时，上游报
`keyframe mode requires first_frame and/or last_frame`。

**根因**：`normalize_video_params()` 只在「由 image 推断模式」的分支里拷贝
`image` / `image_url`；显式给 `mode` 走不到该分支，透传白名单里也没有这两个字段，
于是图片在归一化阶段就被丢掉了。`first_frame` / `last_frame` 因为本来就在白名单里，不受影响。

**改动**：把 `image` / `image_url` 的收集提到模式判定之前，两条分支共用；
推断分支只保留 `mode="keyframe"` 的设定。原有的「模式互斥保护」仍在后面，
所以显式 `text` / `reference` 模式下的图片照旧会被剥掉，不会误传。

- 只动 `video/video-gateway.py` 的 `normalize_video_params()`，配置不变；
- 调用方显式传 `mode` 也安全了；`provider_gen.py` 靠推断的路径行为不变。

## 回滚

- P12（`aspect_ratio`）：备份在 `_backup_p12/video/`（改前的 `video-gateway.py` 与 `video-config.json`）
- P13（显式关键帧丢图）：备份在 `_backup_p13/video/`（改前的 `video-gateway.py`）

直接覆盖对应文件即可。
