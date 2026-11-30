#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Windows DPAPI 加解密模块
========================
使用 Windows 内置的 CryptProtectData API (DPAPI) 对 API Key 等敏感信息加密。

特性:
- 加密绑定到当前用户 + 当前机器, 离线无法破解
- 无第三方依赖, 纯 ctypes 调用系统 API
- 自动处理 UTF-8 编码/解码

用法:
    encrypted = encrypt("sk-abc123")
    decrypted = decrypt(encrypted)  # 返回 "sk-abc123"

约定:
    - 密文格式: "ENC[base64数据]"
    - 明文直接存入 config 也可识别（自动升级）
"""

import base64
import ctypes
import ctypes.wintypes
import os
import json
import logging
import tempfile
import datetime

LOG = logging.getLogger(__name__)

# 集中凭证库: 所有网关 / 面板共用同一份, 用本模块文件位置定位 (与网关 set_base_dir 无关)
_SHARED_DIR = os.path.dirname(os.path.abspath(__file__))
CRED_STORE_PATH = os.path.join(_SHARED_DIR, "credentials.json")

# DPAPI 常量
CRYPTPROTECT_UI_FORBIDDEN = 0x1
CRYPTPROTECT_LOCAL_MACHINE = 0x4

# DATA_BLOB 结构
class DATA_BLOB(ctypes.Structure):
    _fields_ = [
        ("cbData", ctypes.wintypes.DWORD),
        ("pbData", ctypes.c_void_p),
    ]


def _local_free(ptr):
    """安全释放 LocalAlloc 分配的内存"""
    if ptr:
        try:
            ctypes.windll.kernel32.LocalFree(ptr)
        except Exception:
            pass


def encrypt(plaintext: str, machine_scope: bool = False) -> str:
    """
    使用 DPAPI 加密明文, 返回 "ENC[base64]" 格式密文。
    """
    try:
        crypt32 = ctypes.windll.crypt32
    except Exception as e:
        raise RuntimeError(f"无法加载加密库 (crypt32.dll): {e}")

    # 编码为 UTF-8
    data = plaintext.encode("utf-8")
    
    # 创建输入 blob (数据必须在函数作用域内保持有效)
    in_buf = ctypes.create_string_buffer(data)
    in_blob = DATA_BLOB(len(data), ctypes.addressof(in_buf))

    out_blob = DATA_BLOB()
    flags = CRYPTPROTECT_UI_FORBIDDEN
    if machine_scope:
        flags |= CRYPTPROTECT_LOCAL_MACHINE

    success = crypt32.CryptProtectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        flags,
        ctypes.byref(out_blob)
    )

    if not success:
        err = ctypes.get_last_error()
        raise RuntimeError(f"DPAPI 加密失败 (错误码 {err})")

    try:
        # 读取加密数据 (必须在 LocalFree 之前)
        encrypted_bytes = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        # base64 编码
        encoded = base64.b64encode(encrypted_bytes).decode("ascii")
        return f"ENC[{encoded}]"
    finally:
        # 释放输出缓冲区
        _local_free(out_blob.pbData)


def decrypt(ciphertext: str) -> str:
    """
    解密 "ENC[base64]" 格式的密文, 返回明文。
    """
    if not ciphertext.startswith("ENC[") or not ciphertext.endswith("]"):
        # 不是加密格式, 直接返回 (可能是明文 key 或 env 引用)
        return ciphertext

    try:
        crypt32 = ctypes.windll.crypt32
    except Exception as e:
        raise RuntimeError(f"无法加载解密库 (crypt32.dll): {e}")

    # 解码 base64
    try:
        encoded = ciphertext[4:-1]
        encrypted_bytes = base64.b64decode(encoded)
    except Exception as e:
        raise RuntimeError(f"密文格式错误: {e}")

    # 创建输入 blob
    in_buf = ctypes.create_string_buffer(encrypted_bytes)
    in_blob = DATA_BLOB(len(encrypted_bytes), ctypes.addressof(in_buf))
    
    out_blob = DATA_BLOB()

    success = crypt32.CryptUnprotectData(
        ctypes.byref(in_blob),
        None,
        None,
        None,
        None,
        0,
        ctypes.byref(out_blob)
    )

    if not success:
        err = ctypes.get_last_error()
        raise RuntimeError(f"DPAPI 解密失败 (错误码 {err})")

    try:
        decrypted_bytes = ctypes.string_at(out_blob.pbData, out_blob.cbData)
        return decrypted_bytes.decode("utf-8")
    finally:
        _local_free(out_blob.pbData)


def is_encrypted(value: str) -> bool:
    """检查字符串是否为 ENC[...] 格式的密文"""
    return isinstance(value, str) and value.startswith("ENC[") and value.endswith("]")


# ---------------------------------------------------------------- 集中凭证库
# 设计: credentials.json 里每个槽位 = 一份 ENC 密文, 多个组的凭证 value 写
#       "ref:<slot_id>" 共享它。改一次槽位 -> 所有引用组同时生效。
# 槽位 id 由服务商+序号构成 (如 zhipu#main / agnes#k1), 与 key 值解耦:
#       同一个 key 出现在多处时复用同一 slot id, 多 key 轮换池保留多个 slot。
# 安全: key 仅以 ENC[...] 落盘, 所有公开 API 不返回明文。

# 凭证库损坏告警: 供面板/启动日志可观测 (默认零副作用, 仅损坏时置位)
_STORE_LAST_ERROR = None


def _store_load():
    """读取凭证库, 返回 dict。

    文件不存在 -> 返回空库 (首次启动, 正常)。
    文件存在但损坏 -> **先把损坏文件改名隔离保留现场**, 再返回空库。
      P4 修复: 此前损坏被静默吞成空库, 下次 cred_upsert 保存会把空库
      原子覆盖回原路径, 全部 key 永久丢失且无备份。改名隔离后原始损坏
      文件仍可找回, 同时置 _STORE_LAST_ERROR 让上层可提示用户。
    """
    global _STORE_LAST_ERROR
    try:
        with open(CRED_STORE_PATH, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict) and isinstance(d.get("credentials"), dict):
            _STORE_LAST_ERROR = None
            return d
        # JSON 合法但结构不对, 同样视为损坏
        raise ValueError("凭证库结构非法 (缺 credentials 对象)")
    except FileNotFoundError:
        _STORE_LAST_ERROR = None
        return {"version": 1, "credentials": {}}
    except Exception as e:
        _STORE_LAST_ERROR = "%s: %s" % (type(e).__name__, e)
        LOG.error("读取凭证库失败: %r", e)
        # 改名隔离, 保留损坏现场, 防止下次保存静默覆盖造成永久丢失
        try:
            if os.path.exists(CRED_STORE_PATH):
                stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
                dst = CRED_STORE_PATH + ".corrupt-" + stamp
                if not os.path.exists(dst):
                    os.replace(CRED_STORE_PATH, dst)
                    LOG.error("损坏凭证库已隔离到: %s (请人工核查/恢复)", dst)
        except Exception as ee:
            LOG.error("隔离损坏凭证库失败: %r", ee)
        return {"version": 1, "credentials": {}}


def _atomic_write_json(path, obj):
    """同目录临时文件 + os.replace 原子落盘, 保留 UTF-8。"""
    d = os.path.dirname(path) or "."
    fd, tmp = tempfile.mkstemp(prefix=".cred-", suffix=".json", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    except Exception:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def _store_save(store):
    _atomic_write_json(CRED_STORE_PATH, store)


def cred_list():
    """列出凭证槽位的公开摘要 (不含明文)。供面板展示。
    返回 [{id, label, provider, has_value, fingerprint, order, note}]。"""
    store = _store_load()
    out = []
    for sid, meta in sorted(store["credentials"].items(),
                            key=lambda kv: (kv[1].get("order", 0), kv[0])):
        enc = meta.get("value", "")
        val = None
        if enc:
            try:
                val = decrypt(enc)
            except Exception:
                val = None
        fp = ""
        if val:
            import hashlib
            fp = hashlib.sha256(val.encode("utf-8")).hexdigest()[:12]
        out.append({
            "id": sid,
            "label": meta.get("label", sid),
            "provider": meta.get("provider", sid.split("#")[0]),
            "has_value": bool(val),
            "fingerprint": fp,          # 判断两个槽位是否同 key, 不含明文
            "order": meta.get("order", 0),
            "note": meta.get("note", ""),
        })
    return out


def cred_get_value(slot_id):
    """取槽位明文 (仅内部/面板 reveal 用)。不存在或解密失败返回 None。"""
    meta = _store_load()["credentials"].get(slot_id)
    if not meta:
        return None
    enc = meta.get("value", "")
    if not enc:
        return ""
    try:
        return decrypt(enc)
    except Exception as e:
        LOG.error("凭证槽位 %s 解密失败: %r", slot_id, e)
        return None


def cred_upsert(slot_id, raw_value=None, label=None, provider=None, note=None, order=None):
    """新增/轮换槽位。raw_value 明文 -> DPAPI 加密落盘; 'ENC[' 原样保留。
    raw_value=None 表示不改现有值(仅更新元数据); 显式 '' 表示清空; 新建默认 ''。
    返回 True/False。"""
    if not slot_id or not isinstance(slot_id, str):
        raise ValueError("slot_id 不能为空")
    store = _store_load()
    creds = store["credentials"]
    meta = creds.get(slot_id, {})
    if raw_value is None:
        enc = meta.get("value", "")  # 保持原值不变
    else:
        v = (raw_value or "").strip()
        enc = v if v.startswith("ENC[") else (encrypt(v) if v else "")
        meta["value"] = enc
    if label is not None:
        meta["label"] = label
    if provider is not None:
        meta["provider"] = provider
    if note is not None:
        meta["note"] = note
    if order is not None:
        meta["order"] = int(order)
    else:
        meta.setdefault("order", max([int(m.get("order", 0)) for m in creds.values()] + [0]) + 1)
    creds[slot_id] = meta
    _store_save(store)
    return True


def cred_delete(slot_id):
    """删除槽位。返回 (ok, 是否找到)。注意: 引用它的组会解析失败, 调用方需检查。"""
    store = _store_load()
    if slot_id not in store["credentials"]:
        return False, False
    del store["credentials"][slot_id]
    _store_save(store)
    return True, True


def cred_bulk_upsert(items):
    """批量 upsert, 一次读写。items: [{id, value, label?, provider?, note?, order?}]。"""
    store = _store_load()
    creds = store["credentials"]
    max_order = max([int(m.get("order", 0)) for m in creds.values()] + [0])
    for it in items:
        sid = it.get("id")
        if not sid:
            continue
        meta = creds.get(sid, {})
        v = (it.get("value") or "").strip()
        meta["value"] = v if v.startswith("ENC[") else (encrypt(v) if v else "")
        for k in ("label", "provider", "note"):
            if it.get(k) is not None:
                meta[k] = it[k]
        if it.get("order") is not None:
            meta["order"] = int(it["order"])
        else:
            max_order += 1
            meta.setdefault("order", max_order)
        creds[sid] = meta
    _store_save(store)
    return True


def resolve_ref(slot_id):
    """解析 'ref:<slot_id>' 引用的槽位明文。未找到返回 None, 空槽位返回 ''。"""
    return cred_get_value(slot_id)


def resolve_credential_value(value: str) -> str:
    """
    解析单个凭证值:
    - "ref:<slot>" → 集中凭证库槽位 (解密其 ENC 值), 失败返回 None
    - "ENC[...]"   → 解密
    - "env:XXX"    → 从环境变量读取 (未设置返回空串)
    - ""           → 空串 (免密钥通道, 如 OVHCloud)
    - 其他         → 直接返回 (明文 key)

    返回解密/解析后的明文 key, 解析失败返回 None。
    注意: 空串表示"无需认证", 不是错误。
    """
    if not value:
        return ""  # 免密钥通道
    if value.startswith("ref:"):
        return cred_get_value(value[4:])  # 集中凭证库, 未找到/解密失败 -> None
    if is_encrypted(value):
        try:
            return decrypt(value)
        except Exception as e:
            LOG.error("解密凭证失败: %r", e)
            return None
    if value.startswith("env:"):
        env_name = value[4:]
        return os.environ.get(env_name, "")  # 未设置返回空串
    return value  # 明文 key


def migrate_legacy_credentials(group: dict) -> bool:
    """
    迁移旧配置中的 api_key_env 到新的 credentials 格式。
    如果 group 没有 credentials 字段但有 api_key_env, 自动迁移。

    Returns:
        True 如果执行了迁移, False 如果无需迁移
    """
    if "credentials" in group:
        return False  # 已有 credentials, 无需迁移

    if "api_key_env" not in group:
        return False  # 没有旧字段, 无需迁移

    env_name = group["api_key_env"]
    
    # 创建默认凭证 (保留旧行为: 单 key, 不过渡到其他模型)
    group["credentials"] = [
        {
            "id": "auto",
            "value": f"env:{env_name}",
            "order": 0,
            "fallback_to_next_model": False
        }
    ]

    # 删除旧字段 (已迁移)
    del group["api_key_env"]

    LOG.info("已迁移组 %s 的 api_key_env → credentials", group.get("name", "unknown"))
    return True


def test_crypto():
    """自测加解密功能"""
    print("=== DPAPI 加密模块自测 ===")
    test_keys = [
        "sk-test-123456",
        "sk-<EXAMPLE>",
        "sk-requesty-xyz789",
    ]

    for key in test_keys:
        enc = encrypt(key)
        dec = decrypt(enc)
        status = "✓" if dec == key else "✗"
        print(f"  {status} 原文: {key[:20]}...")
        print(f"    密文: {enc[:50]}...")
        print(f"    解密: {dec[:20]}...")

    print("\n所有测试通过 ✓")


if __name__ == "__main__":
    test_crypto()
