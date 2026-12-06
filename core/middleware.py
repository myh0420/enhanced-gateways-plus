# -*- coding: utf-8 -*-
"""
core/middleware.py -- 请求处理管道 (Chain of Responsibility + Strategy + Template Method)

把「协议适配 -> 缓存查询 -> 策略选择(普通/Fusion) -> 上游调用 -> 缓存写回 -> 日志」
做成固定的处理骨架 (Template Method), 每一步是可插拔中间件 (Decorator),
上游调用是可替换策略 (Strategy)。

网关 Handler 只需::

    ctx = RequestContext(method, path, raw, payload, component="llm")
    PIPELINE.run(ctx, invoke=my_invoke)
    # ctx.status / ctx.body / ctx.headers 即为最终响应

新增能力 = 新增一个 Middleware 并 use() 进去, 不用改 Handler。
"""
import time

from . import protocols as P
from . import routing as ROUTE
from .cache import get_cache
from .config import cfg
from .events import BUS
from .fusion import fuse


def is_truncated_response(value):
    """判断响应是否因输出预算耗尽被截断 (OpenAI 协议 finish_reason=length)。

    这类响应**不能缓存**：否则调用方的每次重试都命中同一份半截 JSON，
    既永远修不好，也会让上层误以为是随机故障。只作用于 chat 响应结构，
    image/video 的响应没有 choices 字段，恒为 False。
    """
    if not isinstance(value, dict):
        return False
    choices = value.get("choices")
    if not isinstance(choices, list) or not choices:
        return False
    first = choices[0] if isinstance(choices[0], dict) else {}
    return str(first.get("finish_reason") or "").lower() == "length"


class RequestContext:
    def __init__(self, method, path, raw, payload, component="llm", handler=None):
        self.method = method
        self.path = path
        self.raw = raw or ""
        self.payload = payload if isinstance(payload, dict) else {}
        self.component = component
        self.handler = handler

        self.protocol = "openai"
        self.openai_payload = {}
        self.model = self.payload.get("model", "auto")
        self.is_stream = bool(self.payload.get("stream"))

        self.status = 200
        self.body = {}
        self.headers = {}
        self.short_circuit = False
        self.meta = {}
        self.started = time.time()

    def elapsed_ms(self):
        return int((time.time() - self.started) * 1000)


class Middleware:
    name = "base"

    def before(self, ctx, invoke):
        """返回 True 表示已短路 (不再继续后续中间件与上游调用)。"""
        return False

    def after(self, ctx):
        pass


class ProtocolAdapterMW(Middleware):
    name = "protocol_adapter"

    @staticmethod
    def _carry_harness(ctx):
        """to_openai() 会重建 dict, 把网关内部标记 _eg_harness 带过去。

        这个标记只在本进程内用 (控制「工具被丢弃时是否明确报错」),
        不是客户端字段, 转发前由 handle_chat/_handle_stream 剥掉。
        """
        try:
            if isinstance(ctx.openai_payload, dict) and "_eg_harness" in ctx.payload:
                ctx.openai_payload.setdefault("_eg_harness", ctx.payload["_eg_harness"])
        except Exception:
            pass

    def before(self, ctx, invoke):
        ctx.protocol = P.detect_protocol(ctx.path)
        # openai 家族(含 responses)为原生协议, 始终允许, 不受 protocol 开关限制
        if ctx.protocol in ("openai", "responses"):
            ctx.openai_payload = (P.to_openai(ctx.payload, ctx.protocol, ctx.path)
                                  if ctx.protocol == "responses" else dict(ctx.payload))
            self._carry_harness(ctx)
            ctx.model = ctx.openai_payload.get("model", ctx.model)
            ctx.is_stream = bool(ctx.openai_payload.get("stream"))
            return False
        if not cfg().protocol_enabled(ctx.protocol):
            ctx.status, ctx.body = 400, {"error": {
                "message": "protocol '%s' is disabled in enhanced-config.json" % ctx.protocol}}
            ctx.short_circuit = True
            return True
        unified = P.to_openai(ctx.payload, ctx.protocol, ctx.path)
        ctx.openai_payload = unified
        self._carry_harness(ctx)
        ctx.model = unified.get("model", ctx.model)
        ctx.is_stream = bool(unified.get("stream"))
        BUS.publish("protocol.convert", component=ctx.component,
                    protocol=ctx.protocol, model=ctx.model)
        return False


def compact_messages(messages, drop_empty=True, merge_system=True):
    """
    无损的结构性消息压缩 (不做有语义风险的文本改写):
      - drop_empty: 丢弃 content 为空的消息
      - merge_system: 合并相邻的多条 system 消息为一条
    返回 (新列表, 压缩条数)。输入不被修改。
    """
    if not isinstance(messages, list):
        return messages, 0
    out = []
    for m in messages:
        if not isinstance(m, dict):
            out.append(m)
            continue
        content = m.get("content")
        empty = (content is None or content == "" or content == [] or
                 (isinstance(content, str) and not content.strip()))
        if drop_empty and empty:
            continue
        role = m.get("role")
        if merge_system and role == "system" and out:
            prev = out[-1]
            if isinstance(prev, dict) and prev.get("role") == "system":
                pc, cc = prev.get("content"), content
                if isinstance(pc, str) and isinstance(cc, str):
                    merged = dict(prev)
                    merged["content"] = pc + "\n" + cc
                    out[-1] = merged
                    continue
        out.append(m)
    return out, max(0, len(messages) - len(out))


class TokenCompressionMW(Middleware):
    """请求级 token 压缩; 默认关闭, 仅当 enhanced-config 显式开启时生效。"""
    name = "token_compression"

    def before(self, ctx, invoke):
        if not cfg().token_compression_enabled():
            return False
        opts = cfg().token_compression_cfg()
        msgs = ctx.openai_payload.get("messages")
        if not isinstance(msgs, list):
            return False
        compacted, saved = compact_messages(
            msgs,
            drop_empty=bool(opts.get("drop_empty", True)),
            merge_system=bool(opts.get("merge_system", True)),
        )
        if saved:
            ctx.openai_payload = dict(ctx.openai_payload)
            ctx.openai_payload["messages"] = compacted
            ctx.meta["token_compressed"] = saved
            BUS.publish("token.compress", component=ctx.component, saved=saved)
        return False


class CacheLookupMW(Middleware):
    name = "cache_lookup"

    def before(self, ctx, invoke):
        # 流式 / fusion 不走缓存
        if ctx.is_stream or str(ctx.model).startswith("fusion"):
            return False
        # 客户端显式要求绕过缓存(如"解析失败后重试"): 缓存会让重试拿到同一份坏答案
        if ctx.meta.get("no_cache"):
            return False
        cache = get_cache(ctx.component)
        if not cache.enabled:
            return False
        key = cache.make_key(ctx.component, ctx.openai_payload)
        hit, value = cache.get(key)
        if hit and is_truncated_response(value):
            # 截断响应不可复用：剔除后按 miss 处理，让本次请求真正回源。
            # 这是「重试 3 次仍拿到同一份半截 JSON」的根因修复。
            cache.drop(key)
            hit = False
        if hit:
            ctx.meta["cache_key"] = key
            ctx.meta["cache_hit"] = True
            if isinstance(value, dict):
                # 写入时附带了首次路由的实际服务者 (网关 member ID), 命中时优先用它,
                # 避免上游自报的 body.model 与网关成员 ID 不一致造成标注漂移。
                hint = value.get("_eg_route_hint")
                if isinstance(hint, dict):
                    value = dict(value)
                    value.pop("_eg_route_hint", None)
                    if hint.get("resolved"):
                        ctx.meta["served_model_hint"] = str(hint["resolved"])
                    if hint.get("served_by"):
                        ctx.meta["route_served_by"] = str(hint["served_by"])
                elif value.get("model"):
                    # 兼容旧缓存条目 (没有 hint), 退回到响应体里的 model
                    ctx.meta["served_model_hint"] = str(value["model"])
            ctx.headers["X-Enhanced-Cache"] = "HIT"
            ctx.status = 200
            ctx.body = value
            ctx.short_circuit = True
            return True
        ctx.meta["cache_key"] = key
        ctx.meta["cache_hit"] = False
        return False


class FusionDispatchMW(Middleware):
    name = "fusion_dispatch"

    def __init__(self, available_fn=None):
        self.available_fn = available_fn or (lambda: [])

    def before(self, ctx, invoke):
        name = str(ctx.model)
        if not name.startswith("fusion"):
            return False
        if not cfg().fusion_enabled():
            ctx.status, ctx.body = 400, {"error": {
                "message": "fusion is disabled in enhanced-config.json"}}
            ctx.short_circuit = True
            return True
        fc = cfg().fusion_cfg()
        size = 2 if name.endswith(":fast") else int(fc.get("size", 3))
        payload = dict(ctx.openai_payload)
        payload["stream"] = False
        st, body = fuse(
            payload, invoke, self.available_fn(),
            size=size,
            judge_model=fc.get("judge_model", "auto"),
            timeout_sec=int(fc.get("timeout_sec", 90)),
            event_component=ctx.component,
        )
        ctx.status, ctx.body = st, body
        ctx.meta["fusion"] = True
        ctx.short_circuit = True
        return True


class RouteAuditMW(Middleware):
    """路由变更审计 (Observer): 记录「请求模型 -> 实际模型」并标注「已改路由」。

    排在 ProtocolAdapter 之后 (拿到统一后的 model)、CacheLookup 之前
    (缓存命中也要标注); 由于 after 链逆序执行, 本中间件的 after 会落在
    ResponseConvert 之后 —— 这样即使响应被转成 Anthropic / Gemini / Ollama
    格式, 注入的 ``enhanced_route`` 字段也不会被协议转换覆盖掉。
    """
    name = "route_audit"

    def __init__(self, route_fn=None):
        self.route_fn = route_fn or (lambda: {})

    def before(self, ctx, invoke):
        try:
            snap = self.route_fn() or {}
        except Exception:
            snap = {}
        ROUTE.attach(ctx, snap.get("groups") or [],
                     default_model=snap.get("default_model"),
                     dead_models=snap.get("dead_models"))
        return False

    def after(self, ctx):
        d = ROUTE.detach(ctx)
        if not d:
            return
        resolved = (d.get("resolved")
                    or ctx.meta.get("served_model_hint"))
        if not resolved and isinstance(ctx.body, dict):
            hint = ctx.body.get("model") or ctx.body.get("modelVersion")
            if hint and not str(hint).lower().startswith("fusion"):
                resolved = str(hint)
        result = ROUTE.evaluate(
            d, resolved=resolved, status=ctx.status,
            served_by=ctx.meta.get("route_served_by") or d.get("served_by"))
        for k, v in ROUTE.headers_for(result).items():
            ctx.headers.setdefault(k, v)
        field = ROUTE.body_field(result)
        if field and cfg().route_audit_body() and isinstance(ctx.body, dict):
            ctx.body = dict(ctx.body)      # 浅拷贝, 不污染缓存中的共享响应对象
            ctx.body["enhanced_route"] = field
        if cfg().route_audit_events():
            if result.get("changed"):
                BUS.publish("route.changed", component=ctx.component,
                            requested=result.get("requested_model"),
                            resolved=result.get("resolved_model"),
                            reason=result.get("reason"),
                            group=result.get("group"))
            elif result.get("state") == "unavailable":
                BUS.publish("route.unavailable", component=ctx.component,
                            requested=result.get("requested_model"),
                            reason=result.get("reason"), status=ctx.status)


class ResponseConvertMW(Middleware):
    """把统一 OpenAI 响应转回客户端协议 (after 阶段)。"""
    name = "response_convert"

    def after(self, ctx):
        if ctx.protocol != "openai":
            ctx.body = P.from_openai(ctx.body, ctx.protocol, ctx.model, ctx.status)


class CacheStoreMW(Middleware):
    name = "cache_store"

    def after(self, ctx):
        if ctx.short_circuit and ctx.meta.get("cache_hit"):
            return
        if ctx.meta.get("no_cache"):
            return
        if ctx.meta.get("fusion") or ctx.protocol != "openai" or ctx.is_stream:
            return
        if ctx.status != 200:
            return
        key = ctx.meta.get("cache_key")
        if not key:
            return
        # 截断响应（finish_reason=length）不写缓存：半截 JSON 一旦入库，
        # 后续所有重试都会命中同一份坏结果，且会污染输出预算观测。
        if is_truncated_response(ctx.body):
            return
        cache = get_cache(ctx.component)
        value = ctx.body
        # 把「本次实际由哪个网关成员服务」随缓存一起存下, 命中时标注与首次完全一致。
        d = ctx.meta.get("route")
        if isinstance(value, dict) and isinstance(d, dict):
            hint = {k: d[k] for k in ("resolved", "served_by") if d.get(k)}
            if hint:
                value = dict(value)
                value["_eg_route_hint"] = hint
        if cache.enabled and cache.put(key, value, ctx.status):
            ctx.headers.setdefault("X-Enhanced-Cache", "MISS")


class ObserveMW(Middleware):
    name = "observe"

    def after(self, ctx):
        BUS.publish("request.done", component=ctx.component,
                    protocol=ctx.protocol, model=ctx.model,
                    status=ctx.status, ms=ctx.elapsed_ms(),
                    cache=bool(ctx.meta.get("cache_hit")),
                    fusion=bool(ctx.meta.get("fusion")))
        ctx.headers.setdefault("X-Routed-Via-Enhanced", ctx.component)


class Pipeline:
    """Template Method: 固定 before 链 -> invoke -> after 链。"""

    def __init__(self, component="llm", available_fn=None, route_fn=None):
        self.component = component
        self.mws = [
            ProtocolAdapterMW(),
            TokenCompressionMW(),
            RouteAuditMW(route_fn),
            CacheLookupMW(),
            FusionDispatchMW(available_fn),
            CacheStoreMW(),
            ResponseConvertMW(),
            ObserveMW(),
        ]

    def use(self, mw, index=None):
        if index is None:
            self.mws.append(mw)
        else:
            self.mws.insert(index, mw)
        return self

    def run(self, ctx, invoke):
        short = False
        for mw in self.mws:
            try:
                if mw.before(ctx, invoke):
                    short = True
                    break
            except Exception as e:
                BUS.publish("middleware.error", component=self.component,
                            middleware=mw.name, error=str(e))
                continue
        if not short:
            try:
                st, body = invoke(ctx.model, ctx.openai_payload)
                ctx.status, ctx.body = st, body
            except Exception as e:
                ctx.status = 502
                ctx.body = {"error": {"message": "invoke failed: %s: %s"
                                                 % (type(e).__name__, e)}}
        # after 逆序执行 (Decorator 语义)
        # P4: 不再静默吞异常 —— 每个 after 失败都发 middleware.error 事件,
        # 便于观测此前"响应转换悄悄失败导致空文本"这类问题; 但仍继续其余 after,
        # 不让单个中间件异常中断整条链 (保持零副作用语义)。
        for mw in reversed(self.mws):
            try:
                mw.after(ctx)
            except Exception as e:
                BUS.publish("middleware.error", component=self.component,
                            middleware=mw.name, phase="after",
                            error="%s: %s" % (type(e).__name__, e))
        return ctx


_PIPELINES = {}


def get_pipeline(component="llm", available_fn=None, route_fn=None):
    key = component
    if key not in _PIPELINES:
        _PIPELINES[key] = Pipeline(component, available_fn, route_fn)
    else:
        for mw in _PIPELINES[key].mws:
            if available_fn is not None and isinstance(mw, FusionDispatchMW):
                mw.available_fn = available_fn
            if route_fn is not None and isinstance(mw, RouteAuditMW):
                mw.route_fn = route_fn
    return _PIPELINES[key]
