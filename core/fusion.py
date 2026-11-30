# -*- coding: utf-8 -*-
"""
core/fusion.py -- 多模型融合 (Strategy + Mediator)

虚拟模型 `fusion` / `fusion:fast`:
  1. 把同一个 prompt 并行扇出到 N 个「异构」免费模型 (尽量来自不同上游组)
  2. 收集成功答案
  3. 交给 judge 模型做综合, 输出统一 OpenAI 响应
  4. 任何一步失败都能降级 (只剩 1 个答案就直接用它), 绝不因为融合把请求搞挂

调用方注入 `invoke(model, payload) -> (status, body)`, 本模块不碰任何网关内部状态,
因此 LLM 网关 / 未来其它组件都能复用。

纯标准库 (concurrent.futures)。
"""
import copy
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

from .events import BUS


def pick_diverse(available, size):
    """
    从可用模型里挑 size 个, 尽量分散在不同 group/前缀。
    available: [{"group": str, "model": str}] 或 [str]
    返回 model 名列表。
    """
    norm = []
    for item in available or []:
        if isinstance(item, dict):
            g = str(item.get("group") or item.get("provider") or "")
            m = str(item.get("model") or item.get("id") or "")
        else:
            g, m = "", str(item)
        if m and m not in ("fusion", "auto"):
            norm.append((g, m))
    seen_g, out = set(), []
    # 第一轮: 每组只取一个
    for g, m in norm:
        key = g or m.split("/")[0]
        if key not in seen_g:
            seen_g.add(key)
            out.append(m)
        if len(out) >= size:
            return out
    # 第二轮: 补齐
    for _, m in norm:
        if m not in out:
            out.append(m)
        if len(out) >= size:
            break
    return out


def _answer_text(body):
    """取扇出答案, 复用协议层兼容逻辑 (推理模型 content 为空时回退)。"""
    try:
        from .protocols import extract_text
        return extract_text(body)
    except Exception:
        return ""


_JUDGE_TEMPLATE = """下面是多个模型对同一问题的独立回答。请综合它们，给出一份准确、完整、不重复的最终答案。
只输出最终答案本身，不要提「模型1/模型2」，不要解释你的综合过程。

【问题】
{question}

【各模型的回答】
{answers}
"""


def fuse(payload, invoke, available, size=3, judge_model="auto",
         timeout_sec=90, event_component="llm"):
    """
    :param payload: 统一 OpenAI payload (其中 model 为 fusion)
    :param invoke:  callable(model, payload) -> (status, body)
    :param available: 可用模型清单
    :param size: 扇出模型数
    :return: (status, body)  —— OpenAI 格式
    """
    models = pick_diverse(available, max(2, int(size)))
    if not models:
        return 502, {"error": {"message": "fusion: 没有可用的候选模型"}}

    question = ""
    for m in reversed(payload.get("messages") or []):
        if isinstance(m, dict) and m.get("role") == "user":
            c = m.get("content")
            question = c if isinstance(c, str) else str(c)
            break

    results, used, diag = [], [], []
    BUS.publish("fusion.start", component=event_component,
                models=models, question=question[:120])

    def _one(model):
        p = copy.deepcopy(payload)
        p["model"] = model
        p.pop("_eg_protocol", None)
        p["stream"] = False
        # 推理模型若 token 预算太小, 会把额度全花在 reasoning_content 上,
        # 最终 content 为空。给扇出预留足够预算。
        try:
            p["max_tokens"] = max(int(p.get("max_tokens") or 0), 768)
        except (TypeError, ValueError):
            p["max_tokens"] = 768
        try:
            st, body = invoke(model, p)
            return model, st, body
        except Exception as e:
            return model, 500, {"error": {"message": "%s: %s" % (type(e).__name__, e)}}

    pool = ThreadPoolExecutor(max_workers=len(models))
    try:
        futs = {pool.submit(_one, m): m for m in models}
        try:
            for f in as_completed(futs, timeout=timeout_sec):
                try:
                    model, st, body = f.result()
                except Exception as e:
                    diag.append({"error": "%s: %s" % (type(e).__name__, e)})
                    continue
                txt = _answer_text(body)
                diag.append({
                    "model": model, "status": st, "text_len": len(txt),
                    "keys": list(body.keys())[:6] if isinstance(body, dict) else [],
                })
                BUS.publish("fusion.model_done", component=event_component,
                            model=model, status=st, text_len=len(txt))
                if st == 200 and txt:
                    results.append((model, txt))
                    used.append(model)
        except Exception as e:
            diag.append({"wait_error": "%s: %s" % (type(e).__name__, e)})
    finally:
        # 关键: 不 wait, 否则超时后仍会卡在慢模型上, 失去超时保护
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:  # Python < 3.9 无 cancel_futures
            pool.shutdown(wait=False)

    if not results:
        BUS.publish("fusion.failed", component=event_component, diagnostics=diag)
        return 502, {"error": {"message": "fusion: 所有扇出模型均失败",
                               "diagnostics": diag}}

    if len(results) == 1 or not judge_model:
        body = _wrap(results[0][1], used, payload)
        return 200, body

    answers = "\n\n".join(
        "--- 回答 %d (来自 %s) ---\n%s" % (i + 1, m, t)
        for i, (m, t) in enumerate(results))
    judge_payload = {
        "model": judge_model,
        "messages": [{"role": "user", "content": _JUDGE_TEMPLATE.format(
            question=question, answers=answers)}],
        "stream": False,
        "max_tokens": max(768, int(payload.get("max_tokens") or 0) * 2),
    }
    if judge_payload["model"] in ("fusion", "auto"):
        judge_payload["model"] = results[0][0]  # 避免递归回 fusion
    try:
        st, jbody = invoke(judge_payload["model"], judge_payload)
        final = _answer_text(jbody) if st == 200 else ""
    except Exception:
        final = ""
    if not final:
        # judge 失败 -> 降级为拼接
        final = "\n\n".join(t for _, t in results)
    return 200, _wrap(final, used, payload, judge=judge_payload["model"])


def _wrap(text, used, payload, judge=None):
    meta = {"fusion": True, "models": used, "count": len(used)}
    if judge:
        meta["judge"] = judge
    return {
        "id": "chatcmpl-fusion-%d" % int(time.time()),
        "object": "chat.completion",
        "created": int(time.time()),
        "model": payload.get("model", "fusion"),
        "choices": [{
            "index": 0,
            "message": {"role": "assistant", "content": text},
            "finish_reason": "stop",
        }],
        "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
        "enhanced": meta,
    }
