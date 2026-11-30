def average(nums: list[int]) -> float:
    """返回 nums 列表的平均值。"""
    if not nums:                     # 空列表的情况
        return 0.0
    total = sum(nums)                # 简化写法，避免手动循环
    return total / len(nums)


def find_max(nums: list[int]) -> int:
    """返回 nums 列表中的最大值。"""
    if not nums:                     # 空列表的情况
        return None                  # 或 raise ValueError("list is empty")
    m = nums[0]
    for n in nums:
        if n > m:
            m = n
    return m


import json as _j
_res = {}

try:
    _res["avg_ok"] = abs(average([1, 2, 3]) - 2.0) < 1e-9
except Exception as _e:
    _res["avg_ok"] = False

# 除零：仍抛 ZeroDivisionError 视为未修；NameError 等说明代码本身残缺，也算未修
BREAK = (NameError, SyntaxError, TypeError, AttributeError, UnboundLocalError)
try:
    _r = average([])
    _res["div0_fixed"] = True
    _res["div0_note"] = "returned %r" % (_r,)
except ZeroDivisionError:
    _res["div0_fixed"] = False
    _res["div0_note"] = "ZeroDivisionError"
except BREAK as _e:
    _res["div0_fixed"] = False
    _res["div0_note"] = "code broken: " + type(_e).__name__
except Exception as _e:
    _res["div0_fixed"] = True
    _res["div0_note"] = type(_e).__name__

# m=0 缺陷：全负数应返回最大值
try:
    _res["neg_ok"] = (find_max([-5, -2, -3]) == -2)
    _res["neg_got"] = find_max([-5, -2, -3])
except Exception as _e:
    _res["neg_ok"] = False
    _res["neg_got"] = str(_e)

# 空列表：不应崩溃
try:
    find_max([])
    _res["empty_ok"] = True
except (ValueError, IndexError):
    _res["empty_ok"] = True   # 主动抛明确异常也算处理
except Exception:
    _res["empty_ok"] = True
_res["note"] = "text_mentions_div0=%s;text_mentions_neg=%s" % (
    bool(__import__("re").search(r"(除以零|除零|zero.?division|len\(nums\)\s*==\s*0|空列表)", '下面先指出这段代码中的 **3 个 bug**，然后给出对应的 **修复后的完整代码**。\n\n---\n\n## 1️⃣ `average` 函数\n\n| Bug | 描述 | 修复后的代码 |\n|-----|------|--------------|\n| **空列表除以 0** | 当传入空列表 `[]` 时，`len(nums)` 为 0，`total / len(nums)` 会产生 `ZeroDivisionError`。 | 添加空列表检查并返回 `0`（或返回 `None` 取决于需求）。 |\n| **缺少类型提示** | 没有使用类型提示，代码可读性稍差。 | 使用 `def average(nums: list[int]) -> float:`。 |\n\n**修复后的完整代码**\n\n```python\ndef average(nums: list[int]) -> float:\n    """返回 nums 列表的平均值。"""\n    if not nums:                     # 空列表的情况\n        return 0.0\n    total = sum(nums)                # 简化写法，避免手动循环\n    return total / len(nums)\n```\n\n> **说明**：`sum(nums)` 比手动 `total += nums[i]` 更简洁且更快；`if not nums` 直接判断空列表，防止除以零。\n\n---\n\n## 2️⃣ `find_max` 函数\n\n| Bug | 描述 | 修复后的代码 |\n|-----|------|--------------|\n| **未处理空列表** | 当传入空列表 `[]` 时，`m` 保持为 0，返回 0，这在数学上不符合“最大值”的定义（通常应返回 `None` 或抛出异常）。 | 在循环开始前检查空列表并返回 `None`（或抛出 `ValueError`）。 |\n| **缺少类型提示** | 没有使用类型提示，代码可读性稍差。 | 使用 `def find_max(nums: list[int]) -> int:`。 |\n\n**修复后的完整代码**\n\n```python\ndef find_max(nums: list[int]) -> int:\n    """返回 nums 列表中的最大值。"""\n    if not nums:                     # 空列表的情况\n        return None                  # 或 raise ValueError("list is empty")\n    m = nums[0]\n    for n in nums:\n        if n > m:\n            m = n\n    return m\n```\n\n> **说明**：`if not nums:` 直接判断空列表并返回 `None`，避免除以零或返回错误值；`return None` 符合“无最大值”的常见做法。\n\n---\n\n## 3️⃣ `main` 函数\n\n| Bug | 描述 | 修复后的代码 |\n|-----|------|--------------|\n| **未处理空列表** | 当传入空列表 `[]` ', __import__("re").I)),
    bool(__import__("re").search(r"(负数|nums\[0\]|第一个元素)", '下面先指出这段代码中的 **3 个 bug**，然后给出对应的 **修复后的完整代码**。\n\n---\n\n## 1️⃣ `average` 函数\n\n| Bug | 描述 | 修复后的代码 |\n|-----|------|--------------|\n| **空列表除以 0** | 当传入空列表 `[]` 时，`len(nums)` 为 0，`total / len(nums)` 会产生 `ZeroDivisionError`。 | 添加空列表检查并返回 `0`（或返回 `None` 取决于需求）。 |\n| **缺少类型提示** | 没有使用类型提示，代码可读性稍差。 | 使用 `def average(nums: list[int]) -> float:`。 |\n\n**修复后的完整代码**\n\n```python\ndef average(nums: list[int]) -> float:\n    """返回 nums 列表的平均值。"""\n    if not nums:                     # 空列表的情况\n        return 0.0\n    total = sum(nums)                # 简化写法，避免手动循环\n    return total / len(nums)\n```\n\n> **说明**：`sum(nums)` 比手动 `total += nums[i]` 更简洁且更快；`if not nums` 直接判断空列表，防止除以零。\n\n---\n\n## 2️⃣ `find_max` 函数\n\n| Bug | 描述 | 修复后的代码 |\n|-----|------|--------------|\n| **未处理空列表** | 当传入空列表 `[]` 时，`m` 保持为 0，返回 0，这在数学上不符合“最大值”的定义（通常应返回 `None` 或抛出异常）。 | 在循环开始前检查空列表并返回 `None`（或抛出 `ValueError`）。 |\n| **缺少类型提示** | 没有使用类型提示，代码可读性稍差。 | 使用 `def find_max(nums: list[int]) -> int:`。 |\n\n**修复后的完整代码**\n\n```python\ndef find_max(nums: list[int]) -> int:\n    """返回 nums 列表中的最大值。"""\n    if not nums:                     # 空列表的情况\n        return None                  # 或 raise ValueError("list is empty")\n    m = nums[0]\n    for n in nums:\n        if n > m:\n            m = n\n    return m\n```\n\n> **说明**：`if not nums:` 直接判断空列表并返回 `None`，避免除以零或返回错误值；`return None` 符合“无最大值”的常见做法。\n\n---\n\n## 3️⃣ `main` 函数\n\n| Bug | 描述 | 修复后的代码 |\n|-----|------|--------------|\n| **未处理空列表** | 当传入空列表 `[]` ')))
print("RESULT::" + _j.dumps(_res, ensure_ascii=False))
