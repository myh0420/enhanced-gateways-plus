#!/usr/bin/env python3
"""临时测试：代理问题诊断和修复方案验证脚本"""

import urllib.request
import os

def test_with_proxy():
    """用默认配置访问 (会走 HTTP_PROXY)"""
    print("\n[测试 1] 使用系统代理配置:")
    print(f"HTTP_PROXY={os.environ.get('HTTP_PROXY', '未设置')}")
    
    url = "https://apihub.agnes-ai.com/v1/models"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"成功！状态码：{resp.status}")
            return True
    except Exception as e:
        print(f"失败：{e}")
        return False

def test_without_proxy():
    """显式禁用代理后访问"""
    print("\n[测试 2] 显式禁用代理:")
    
    # 保存原始值
    http_proxy = os.environ.get('HTTP_PROXY')
    https_proxy = os.environ.get('HTTPS_PROXY')
    
    # 临时清空代理
    os.environ.pop('HTTP_PROXY', None)
    os.environ.pop('HTTPS_PROXY', None)
    
    url = "https://apihub.agnes-apis.com/v1/models"
    req = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            print(f"成功！状态码：{resp.status}")
            result = True
    except Exception as e:
        print(f"失败：{e}")
        result = False
    finally:
        # 恢复原始值
        if http_proxy:
            os.environ['HTTP_PROXY'] = http_proxy
        if https_proxy:
            os.environ['HTTPS_PROXY'] = https_proxy
    
    return result

if __name__ == "__main__":
    print("=" * 60)
    print("网关代理问题诊断")
    print("=" * 60)
    
    r1 = test_with_proxy()
    r2 = test_without_proxy()
    
    print("\n" + "=" * 60)
    print("结论:")
    print(f"  带代理：{'✓ 成功' if r1 else '✗ 失败'}")
    print(f"  禁代理：{'✓ 成功' if r2 else '✗ 失败'}")
    
    if not r1 and r2:
        print("\n🔴 确认是代理导致超时！需要在网关代码中禁用系统代理。")
    elif r1 and r2:
        print("\n🟢 两种方式都正常，可能代理配置本身没问题。")
    else:
        print("\n🟠 两种都失败，可能是网络或其他问题。")
