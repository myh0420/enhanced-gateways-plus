# -*- coding: utf-8 -*-
"""shared/out_budget.py -- 输出预算观测库 (P6)

背景
----
免费上游普遍**不公布** max_output_tokens。实测 pollinations 的 openai-fast 在
调用方请求 max_tokens=8192 时，只输出 1500 completion_tokens 就返回
finish_reason="length"，把 JSON 截断成不可解析的半截；调用方重试 3 次只会
反复拿到同一份截断结果（网关缓存又把它原样复用了），白耗时间。

本模块解决「取不到也要知道」：把每个「组::模型」的已知输出天花板记下来，
供路由层在发请求**之前**就把明显不够的成员剔掉，避免来回切换试错。

观测口径（关键，防止误判）
--------------------------
finish_reason=length 有两种完全不同的成因：
  * 上游硬顶  : completion_tokens 明显小于调用方请求的 max_tokens
                -> 这才是模型/通道的真实输出上限，记 out_max
  * 预算用尽  : completion_tokens ≈ 调用方请求的 max_tokens
                -> 是调用方自己设的预算，不代表上游能力，**不记天花板**

若不加区分，一次 max_tokens=100 的短请求就会把 out_max 压到 100，
之后所有长请求都会被误杀。

数据来源与优先级
----------------
manual(配置手工) > observed(运行时观测) > upstream(/models 元数据)

落盘
----
默认 <gateway dir>/out-budget.json（与 dead-models.json 同级），原子写。
结构::

    {"version": 1,
     "models": {"pollinations-free::openai-fast":
                 {"out_max": 1500, "source": "observed",
                  "truncations": 3, "ok_max": 1200, "ts": 1795518115}}}

线程安全，纯标准库。
"""
import json
import os
import threading
import time

MAX_MODELS = 500          # LRU 上限，防止无限增长
LENGTH_NEAR_RATIO = 0.95  # completion/requested >= 该比例 -> 视为「调用方预算用尽」


def _norm(name):
    return str(name or "").strip().lower()


def model_key(group, model):
    """观测粒度 = 组::模型（不含 key_id）。

    1500 这种上限通常绑在模型/通道上，同一模型的不同 key 共享，按 key 记会
    把同一事实重复 N 份，还容易因某个 key 偶发小响应污染判断。
    """
    return "%s::%s" % (_norm(group), _norm(model))


def _as_int(v):
    try:
        n = int(float(v))
        return n if n > 0 else 0
    except (TypeError, ValueError):
        return 0


def extract_upstream_limit(meta):
    """从 /models 单条元数据里提取输出上限（取不到返回 0）。

    各家字段名不统一，按常见程度依次尝试。只认「输出」语义，绝不拿
    context_length / context_window 顶替（那是输入窗口，量级完全不同）。
    """
    if not isinstance(meta, dict):
        return 0
    # 常见扁平字段
    for k in ("max_output_tokens", "max_completion_tokens", "output_tokens",
              "max_response_tokens", "max_tokens"):
        n = _as_int(meta.get(k))
        if n:
            return n
    # 嵌套结构：OpenRouter 风格 top_provider / limits
    for holder in ("top_provider", "limits", "capabilities", "pricing_limits"):
        sub = meta.get(holder)
        if isinstance(sub, dict):
            for k in ("max_completion_tokens", "max_output_tokens", "output_tokens"):
                n = _as_int(sub.get(k))
                if n:
                    return n
    return 0


class OutBudget:
    """输出预算观测库。所有方法线程安全，写盘失败不影响主流程。"""

    def __init__(self, path, enabled=True):
        self.path = path
        self.enabled = bool(enabled)
        self._lock = threading.RLock()
        self._state = {"version": 1, "models": {}}
        self._dirty = False
        self._load()

    # ------------------------------------------------------------ io
    def _load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict) and isinstance(data.get("models"), dict):
                self._state = {"version": 1, "models": data["models"]}
        except FileNotFoundError:
            pass
        except Exception:
            # 损坏文件隔离，避免每次启动都解析失败（与 crypto_dpapi 同策略）
            try:
                bad = "%s.corrupt-%s" % (self.path, time.strftime("%Y%m%d-%H%M%S"))
                os.replace(self.path, bad)
            except OSError:
                pass

    def _save(self):
        """原子写：tmp + replace。失败静默（观测数据不值得中断主流程）。"""
        if not self.enabled:
            return False
        try:
            d = os.path.dirname(self.path)
            if d:
                os.makedirs(d, exist_ok=True)
            tmp = self.path + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self._state, f, ensure_ascii=False, indent=2)
            os.replace(tmp, self.path)
            self._dirty = False
            return True
        except Exception:
            return False

    def _trim(self, models):
        if len(models) <= MAX_MODELS:
            return
        olds = sorted(models, key=lambda k: models[k].get("ts", 0))
        for k in olds[:len(models) - MAX_MODELS]:
            models.pop(k, None)

    # ------------------------------------------------------------ query
    def get(self, group, model):
        """返回该「组::模型」的观测记录（深拷贝），无则 None。"""
        with self._lock:
            ent = self._state["models"].get(model_key(group, model))
            return dict(ent) if isinstance(ent, dict) else None

    def limit(self, group, model):
        """已知输出天花板；未知返回 0（调用方据此不做硬筛）。"""
        ent = self.get(group, model)
        return _as_int((ent or {}).get("out_max"))

    def snapshot(self, limit=100):
        with self._lock:
            items = sorted(self._state["models"].items(),
                           key=lambda kv: kv[1].get("ts", 0), reverse=True)
            return {k: dict(v) for k, v in items[:limit]}

    def stats(self):
        with self._lock:
            models = self._state["models"]
            known = [v for v in models.values() if _as_int(v.get("out_max"))]
            return {
                "enabled": self.enabled,
                "path": self.path,
                "tracked": len(models),
                "known_limits": len(known),
            }

    # ------------------------------------------------------------ write
    def set_upstream(self, group, model, out_max, force=False):
        """写入 /models 元数据里的上限。

        默认不覆盖 observed 记录：运行时实测比目录声明更可信（目录常写理论值，
        实际通道可能更小）。
        """
        n = _as_int(out_max)
        if not n or not self.enabled:
            return False
        with self._lock:
            models = self._state["models"]
            k = model_key(group, model)
            ent = models.get(k) or {}
            cur_src = ent.get("source") or ""
            if not force and cur_src in ("observed", "manual"):
                return False
            if _as_int(ent.get("out_max")) == n and cur_src == "upstream":
                return False
            ent.update({"out_max": n, "source": "upstream",
                        "ts": int(time.time())})
            ent.setdefault("truncations", 0)
            ent.setdefault("ok_max", 0)
            models[k] = ent
            self._trim(models)
        return self._save()

    def observe(self, group, model, finish_reason, completion_tokens,
                requested_max=0):
        """用一次真实的 200 响应校准天花板。

        返回 (out_max, changed)。changed=True 表示本次改动了记录（需要落盘）。
        """
        if not self.enabled:
            return 0, False
        ct = _as_int(completion_tokens)
        if not ct:
            return 0, False
        req = _as_int(requested_max)
        fr = str(finish_reason or "").lower()

        with self._lock:
            models = self._state["models"]
            k = model_key(group, model)
            ent = dict(models.get(k) or {})
            old_max = _as_int(ent.get("out_max"))
            ok_max = _as_int(ent.get("ok_max"))
            truncations = _as_int(ent.get("truncations"))
            src = ent.get("source") or ""
            changed = False

            if fr == "length":
                # 区分「上游硬顶」与「调用方预算用尽」
                if req and ct >= req * LENGTH_NEAR_RATIO:
                    # 调用方自己设的预算 -> 不是天花板，只记一次，别污染 out_max
                    return old_max, False
                if old_max and ct >= old_max:
                    # 这次截断点比已知天花板还大 -> 说明天花板记录偏保守/已放宽
                    # 取 min 会把它压小，这里保持原值更稳。
                    return old_max, False
                new_max = ct
                ent.update({"out_max": new_max, "source": "manual" if src == "manual" else "observed",
                            "truncations": truncations + 1, "ts": int(time.time())})
                ent.setdefault("ok_max", ok_max)
                changed = True
                out = new_max
            elif fr == "stop":
                # 正常收尾：记录「已证明能输出这么多」，用于上游放宽后回升
                if ct > ok_max:
                    ent["ok_max"] = ct
                    changed = True
                if old_max and ct >= old_max:
                    # 本次未截断且达到/超过旧天花板 -> 天花板至少是 ct，上调
                    ent.update({"out_max": ct, "source": "observed",
                                "truncations": 0, "ts": int(time.time())})
                    changed = True
                elif not old_max and ct > 0:
                    # 无天花板记录时，不拿 stop 的 ct 当下限（stop 可能只是内容短）
                    ent.setdefault("ok_max", ct)
                out = _as_int(ent.get("out_max"))
            else:
                return old_max, False

            if changed:
                models[k] = ent
                self._trim(models)
                self._dirty = True
        if changed:
            self._save()
        return out, changed


# ---------------------------------------------------------------- 全局单例
_STORE = None
_STORE_LOCK = threading.Lock()


def init(path, enabled=True):
    """初始化全局库（进程启动时调一次）。重复调用会重建。"""
    global _STORE
    with _STORE_LOCK:
        _STORE = OutBudget(path, enabled=enabled)
    return _STORE


def store():
    return _STORE
