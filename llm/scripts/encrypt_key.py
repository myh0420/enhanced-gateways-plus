#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
密钥加密工具
============
交互式输入明文 API Key，输出 DPAPI 加密配置片段，可直接粘贴到 gateway-config.json。

用法：
    python scripts/encrypt_key.py

示例输出：
    {
      "id": "backup1",
      "value": "ENC[AQAAANCMnd8BFdERjHoAwE/Cl+sB...]",
      "order": 1,
      "fallback_to_next_model": true
    }
"""

import sys
import os

# 添加父目录到路径以便导入 crypto_dpapi
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

try:
    import crypto_dpapi
except ImportError as e:
    print(f"错误: 无法导入 crypto_dpapi: {e}")
    print("请确保在网关项目的 llm\\ 目录下运行此脚本。")
    sys.exit(1)


def get_input(prompt, default=""):
    """获取用户输入，支持默认值."""
    if default:
        prompt = f"{prompt} [{default}]: "
    else:
        prompt = f"{prompt}: "
    try:
        value = input(prompt).strip()
        return value if value else default
    except EOFError:
        return default


def main():
    print("=" * 60)
    print("  Free LLM Gateway - API Key 加密工具")
    print("=" * 60)
    print()
    print("说明:")
    print("  - 使用 Windows DPAPI 加密，密钥绑定当前用户+机器")
    print("  - 加密后存储为 ENC[...] 格式，配置文件中的密钥将安全")
    print()

    # 获取配置信息
    key_id = get_input("请输入 Key ID", "backup1")
    order_str = get_input("请输入优先级 (数字越小越优先)", "1")
    try:
        order = int(order_str)
    except ValueError:
        print("警告: 无效的 order，使用默认值 1")
        order = 1

    fallback_str = get_input("是否允许切换到下一个模型? (yes/no)", "no")
    fallback = fallback_str.lower() in ("yes", "y", "true", "1")

    # 获取明文 key
    print()
    print("注意: 明文 key 不会保存到任何文件")
    plaintext = get_input("请输入 API Key (明文)")

    if not plaintext:
        print("错误: Key 不能为空")
        sys.exit(1)

    # 加密
    print()
    print("正在加密...")
    try:
        encrypted = crypto_dpapi.encrypt(plaintext)
    except Exception as e:
        print(f"错误: 加密失败 - {e}")
        sys.exit(1)

    # 验证解密
    decrypted = crypto_dpapi.decrypt(encrypted)
    if decrypted != plaintext:
        print("警告: 解密验证失败，加密可能有问题")
        sys.exit(1)

    # 输出配置片段
    print()
    print("=" * 60)
    print("  加密完成! 配置片段如下:")
    print("=" * 60)
    print()
    print(f'    {{')
    print(f'      "id": "{key_id}",')
    print(f'      "value": "{encrypted}",')
    print(f'      "order": {order},')
    print(f'      "fallback_to_next_model": {fallback}')
    print(f'    }}')
    print()
    print("将此片段添加到 gateway-config.json 对应组的 credentials 数组中。")
    print()

    # 提供完整配置示例
    print("=" * 60)
    print("  完整 credentials 数组示例:")
    print("=" * 60)
    print()
    print('    "credentials": [')
    print(f'      {{ "id": "main", "value": "env:AGNES_API_KEY", "order": 0, "fallback_to_next_model": false }},')
    print(f'      {{')
    print(f'        "id": "{key_id}",')
    print(f'        "value": "{encrypted}",')
    print(f'        "order": {order},')
    print(f'        "fallback_to_next_model": {fallback}')
    print(f'      }}')
    print('    ]')
    print()


if __name__ == "__main__":
    main()
