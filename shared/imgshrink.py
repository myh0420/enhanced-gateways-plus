# -*- coding: utf-8 -*-
"""参考图压缩共享实现 (图片网关 / 视频网关共用)。

背景: 上游对请求体大小敏感 —— agnes 收到 ~1MB 以上的 base64 参考图会直接断连
(WinError 10053 / 502), 表现为"图生图偶发失败"或"卡很久后报错"。本模块在把参考图
发给上游之前, 把**超标**的图压进配置上限。

设计原则:
  * 只压超标的: 未超标的图直接原样返回, 不打开 PIL, 零开销零画质损失。
  * 只影响体积: 超标才重编码; 先摆正 EXIF -> 等比缩边 -> 递减质量 -> 仍超再缩边。
  * 绝不致命: 解码失败 / 没装 Pillow / 压完反而更大 / GIF(可能含动画) 一律回退原图。

配置 (网关 config 顶层, 段名默认 reference_image):
    "reference_image": {
      "compress": true, "max_kb": 700, "max_side": 2048,
      "format": "jpeg", "quality_start": 90, "quality_min": 58
    }
"""

import base64
import io
import os

DEFAULTS = {
    "compress": True,
    "max_kb": 700,
    "max_side": 2048,
    "format": "jpeg",
    "quality_start": 90,
    "quality_min": 58,
}

PIL_OK = None          # 惰性探测结果: None 未探测 / True 可用 / False 不可用
IMG_EXTS = (".png", ".jpg", ".jpeg", ".webp", ".gif")


def resolve_limits(cfg, key="reference_image"):
    """从网关配置取压缩参数, 缺项用默认值补齐。"""
    d = dict(DEFAULTS)
    d.update((cfg or {}).get(key) or {})
    for k in ("max_kb", "max_side", "quality_start", "quality_min"):
        try:
            d[k] = int(d[k])
        except Exception:
            d[k] = DEFAULTS[k]
    return d


def human_size(n):
    return ("%.0fKB" % (n / 1024.0)) if n < 1048576 else ("%.2fMB" % (n / 1048576.0))


def sniff_ext(data):
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return ".png"
    if data[:3] == b"\xff\xd8\xff":
        return ".jpg"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ".webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return ".gif"
    return ".png"


def looks_like_image(data):
    """靠魔数判断是不是图片字节 (避免把非图 base64 当图去解码)。"""
    return (data[:8] == b"\x89PNG\r\n\x1a\n" or data[:3] == b"\xff\xd8\xff"
            or (data[:4] == b"RIFF" and data[8:12] == b"WEBP")
            or data[:6] in (b"GIF87a", b"GIF89a"))


def shrink_image_bytes(data, ext, limits=None, enabled=True, log=None, logw=None):
    """把单张图压进 limits 上限, 返回 (bytes, ext)。

    未超标 -> 原字节原样返回 (同一对象); 任何异常 -> 回退原图。
    log / logw 为可选的日志回调 (msg, *args)。
    """
    lim = limits or DEFAULTS
    if not enabled or not lim.get("compress", True):
        return data, ext
    max_bytes = max(64, int(lim.get("max_kb", 700))) * 1024
    max_side = max(256, int(lim.get("max_side", 2048)))
    if len(data) <= max_bytes:
        return data, ext                      # 快路径: 没超标, 不碰 PIL
    if ext == ".gif":
        if logw:
            logw("参考图 %.1fKB 超标但为 GIF(可能含动画), 跳过压缩", len(data) / 1024.0)
        return data, ext
    global PIL_OK
    if PIL_OK is None:
        try:
            from PIL import Image  # noqa: F401
            PIL_OK = True
        except Exception:
            PIL_OK = False
    if not PIL_OK:
        if logw:
            logw("参考图压缩跳过: 当前 Python 未安装 Pillow")
        return data, ext
    try:
        from PIL import Image, ImageOps
        im = Image.open(io.BytesIO(data))
        im.load()
    except Exception as e:
        if logw:
            logw("参考图无法解码, 用原图: %s", e)
        return data, ext
    try:
        org_size = im.size
        org_len = len(data)
        try:
            im = ImageOps.exif_transpose(im)      # 相机竖拍图先摆正
        except Exception:
            pass
        if im.mode in ("RGBA", "LA", "P", "CMYK"):
            bg = Image.new("RGB", im.size, (255, 255, 255))
            src = im.convert("RGBA")
            bg.paste(src, mask=src.split()[-1])
            im = bg
        elif im.mode != "RGB":
            im = im.convert("RGB")

        fmt = str(lim.get("format", "jpeg")).lower()
        if fmt not in ("jpeg", "webp", "png"):
            fmt = "jpeg"
        pil_fmt = {"jpeg": "JPEG", "webp": "WEBP", "png": "PNG"}[fmt]
        ext_out = {"jpeg": ".jpg", "webp": ".webp", "png": ".png"}[fmt]
        qmin = max(30, min(95, int(lim.get("quality_min", 58))))
        q0 = max(qmin, min(95, int(lim.get("quality_start", 90))))

        best = None
        side = max_side
        for _ in range(6):
            cur = im
            if max(cur.size) > side:
                sc = side / float(max(cur.size))
                cur = cur.resize((max(1, int(cur.width * sc)), max(1, int(cur.height * sc))),
                                 Image.LANCZOS)
            q = q0
            buf = b""
            while q >= qmin:
                out = io.BytesIO()
                if pil_fmt == "PNG":
                    cur.save(out, "PNG", optimize=True)
                else:
                    kw = {"quality": q, "method": 4} if pil_fmt == "WEBP" else \
                         {"quality": q, "optimize": True, "progressive": True}
                    cur.save(out, pil_fmt, **kw)
                buf = out.getvalue()
                if best is None or len(buf) < len(best[0]):
                    best = (buf, cur.size)
                if len(buf) <= max_bytes:
                    break
                q -= 8
            if len(best[0]) <= max_bytes:
                break
            side = int(side * 0.8)
            if side < 256:
                break

        if not best or len(best[0]) >= org_len:
            return data, ext                      # 压不动 / 压完更大 -> 保留原图
        new_len, new_size = len(best[0]), best[1]
        if log:
            log("参考图已压缩: %s -> %s | %dx%d -> %dx%d | %s(%dKB 上限)",
                human_size(org_len), human_size(new_len),
                org_size[0], org_size[1], new_size[0], new_size[1],
                ext_out, max_bytes // 1024)
        return best[0], ext_out
    except Exception as e:
        if logw:
            logw("参考图压缩失败, 用原图: %s: %s", type(e).__name__, e)
        return data, ext


def _mime_of(ext):
    return "jpeg" if ext in (".jpg", ".jpeg") else ext.lstrip(".")


def make_data_uri(data, ext):
    if ext not in IMG_EXTS:
        ext = sniff_ext(data)
    return "data:image/%s;base64,%s" % (_mime_of(ext), base64.b64encode(data).decode())


def split_data_uri(s):
    """'data:image/png;base64,xxx' -> (bytes, ext); 非 base64 图片 URI 返回 None。"""
    if not s.startswith("data:"):
        return None
    head, sep, b64 = s.partition(",")
    if not sep or ";base64" not in head or not head.startswith("data:image/"):
        return None
    try:
        data = base64.b64decode(b64, validate=False)
    except Exception:
        return None
    return data, sniff_ext(data)


def maybe_shrink_value(s, limits=None, enabled=True, log=None, logw=None, where=""):
    """按"原形态"压缩一个图像字段值, 返回新值:
       data URI  -> data URI; 裸 base64 -> 裸 base64; 其它(http URL / 本地路径) 原样返回。
    视频网关用: 首尾帧既可能是 URL 也可能是 base64, 只压后者。
    """
    lim = limits or DEFAULTS
    if not enabled or not lim.get("compress", True):
        return s
    if not isinstance(s, str) or not s.strip():
        return s
    v = s.strip()
    max_bytes = max(64, int(lim.get("max_kb", 700))) * 1024
    prefix = ("%s: " % where) if where else ""

    if v.startswith("data:"):
        parsed = split_data_uri(v)
        if parsed is None:
            return s                          # 非 base64 的 data URI, 原样
        data, ext = parsed
        if len(data) <= max_bytes:
            return s
        nb, next_ext = prep(data, ext, lim, log, logw, prefix)
        if nb is data:
            return s
        return make_data_uri(nb, next_ext)

    if v.startswith("http://") or v.startswith("https://"):
        return s                              # URL 由上游自己下载, body 很小, 不动
    if len(v) * 3 // 4 <= max_bytes:
        return s                              # 裸 base64 未超标
    if os.sep in v or v.startswith(("/", "./", "../")) or os.path.isabs(v):
        return s                              # 本地路径: 现状是透传, 不擅自改语义
    try:
        data = base64.b64decode(v, validate=False)
    except Exception:
        return s
    if not looks_like_image(data):
        return s                              # 不是图片 base64, 别乱动
    nb, next_ext = prep(data, sniff_ext(data), lim, log, logw, prefix)
    if nb is data:
        return s
    return base64.b64encode(nb).decode()


def prep(data, ext, lim, log, logw, prefix=""):
    """带字段名的压缩包装: 日志前加 'first_frame: ' 之类的前缀。"""
    if not prefix:
        return shrink_image_bytes(data, ext, lim, True, log, logw)
    _log = (lambda m, *a: log(prefix + m, *a)) if log else None
    _logw = (lambda m, *a: logw(prefix + m, *a)) if logw else None
    return shrink_image_bytes(data, ext, lim, True, _log, _logw)
