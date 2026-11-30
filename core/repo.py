# -*- coding: utf-8 -*-
"""
core/repo.py -- 统一状态读写仓库 (Repository 模式)

把散落在三网关里的 `open(...,"w") + os.replace` 收敛成一处:
  * 原子写 (临时文件 + os.replace), 避免半截 json
  * 读失败自动返回默认值, 绝不因状态文件损坏导致网关起不来
  * 线程安全

同时提供 ConfigRepo: 把「解析出的端口写回组件 CFG」这一动作封装起来,
保证代码里所有 CFG["port"] / CFG["listen"]["port"] 引用都指向同一个端口。
"""
import json
import os
import threading


class JsonRepo:
    def __init__(self, path, default=None, autosave=True):
        self.path = path
        self.default = default if default is not None else {}
        self.autosave = autosave
        self._lock = threading.RLock()

    def read(self):
        with self._lock:
            try:
                with open(self.path, "r", encoding="utf-8") as f:
                    return json.load(f)
            except Exception:
                return json.loads(json.dumps(self.default))

    def write(self, obj):
        with self._lock:
            try:
                d = os.path.dirname(self.path)
                if d:
                    os.makedirs(d, exist_ok=True)
                tmp = self.path + ".tmp"
                with open(tmp, "w", encoding="utf-8") as f:
                    json.dump(obj, f, ensure_ascii=False, indent=2)
                os.replace(tmp, self.path)
                return True
            except Exception:
                return False

    def update(self, mutator):
        """read -> mutator(obj) -> write, 全程持锁。"""
        with self._lock:
            obj = self.read()
            mutator(obj)
            if self.autosave:
                self.write(obj)
            return obj

    def clear(self):
        return self.write(json.loads(json.dumps(self.default)))


def apply_port_to_cfg(cfg, component, port):
    """
    把解析出的端口写回组件配置字典, 兼容三种历史结构:
      * llm   : cfg["listen"]["port"]
      * image / video : cfg["port"]
    返回写回后的 cfg (原地修改)。
    """
    if component == "llm":
        listen = cfg.get("listen")
        if isinstance(listen, dict):
            listen["port"] = port
        else:
            cfg["listen"] = {"host": "127.0.0.1", "port": port}
    else:
        cfg["port"] = port
    return cfg
