def average(nums):
    if not nums:
        return 0  # 或 raise ValueError("Cannot compute average of empty list")
    total = 0
    for i in range(len(nums)):
        total += nums[i]
    return total / len(nums)

def find_max(nums):
    if not nums:
        return None  # 或 raise ValueError("Cannot find max of empty list")
    m = nums[0]
    for n in nums:
        if n > m:
            m = n
    return m

def main():
    data = [1, 2, 3]
    print(average(data))
    print(find_max([]))  # 现在会安全地输出 None，而不是报错或返回错误值

if __name__ == "__main__":
    main()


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
    bool(__import__("re").search(r"(除以零|除零|zero.?division|len\(nums\)\s*==\s*0|空列表)", '这段代码确实存在 3 个明显的 bug，下面逐个指出并给出修复后的完整代码：\n\n### Bug 1：`average` 函数中当 `nums` 为空时会导致除零错误\n- **问题**：如果传入空列表 `[]`，`len(nums)` 为 0，执行 `total / len(nums)` 时会抛出 `ZeroDivisionError`。\n- **修复**：在除法前检查列表是否为空，若为空则返回 0 或抛出更明确的异常（这里选择返回 0 以符合常见约定）。\n\n### Bug 2：`find_max` 函数中当 `nums` 为空时返回错误值\n- **问题**：当传入空列表 `[]` 时，`m` 初始化为 0，但循环不会执行，直接返回 0。然而，空列表没有最大值，返回 0 是误导性的（例如输入 `[-5]` 时，`m=0` 会大于 `-5`，导致错误）。\n- **修复**：在遍历前检查列表是否为空，若为空则返回 `None` 或抛出异常（这里选择返回 `None` 以明确表示无最大值）。\n\n### Bug 3：`find_max` 函数中初始值 `m` 的选择不当\n- **问题**：即使列表非空，若所有元素都是负数（如 `[-1, -2, -3]`），初始值 `m = 0` 会导致 `n > m` 永远为假，最终返回 0 而非真正的最大值 `-1`。\n- **修复**：将初始值 `m` 设为列表中的第一个元素，确保能正确比较。\n\n---\n\n### 修复后的完整代码：\n\n```python\ndef average(nums):\n    if not nums:\n        return 0  # 或 raise ValueError("Cannot compute average of empty list")\n    total = 0\n    for i in range(len(nums)):\n        total += nums[i]\n    return total / len(nums)\n\ndef find_max(nums):\n    if not nums:\n        return None  # 或 raise ValueError("Cannot find max of empty list")\n    m = nums[0]\n    for n in nums:\n        if n > m:\n            m = n\n    return m\n\ndef main():\n    data = [1, 2, 3]\n    print(average(data))\n    print(find_max([]))  # 现在会安全地输出 None，而不是报错或返回错误值\n\nif __name__ == "__main__":\n    main()\n```\n\n### 验证修复：\n- `average([1, 2, 3])` → 输出 `2.0`\n- `average([])` → 输出 `0`（可根据需求调整）\n- `find_max([1, 2, 3])` → 输出 `3`\n- `find_max([-1, -2, -3])` → 输出 `-1`\n- `find_max([])` → 输出 `None`\n\n这样既避免了运行时错误，又保证了逻辑的正确性。', __import__("re").I)),
    bool(__import__("re").search(r"(负数|nums\[0\]|第一个元素)", '这段代码确实存在 3 个明显的 bug，下面逐个指出并给出修复后的完整代码：\n\n### Bug 1：`average` 函数中当 `nums` 为空时会导致除零错误\n- **问题**：如果传入空列表 `[]`，`len(nums)` 为 0，执行 `total / len(nums)` 时会抛出 `ZeroDivisionError`。\n- **修复**：在除法前检查列表是否为空，若为空则返回 0 或抛出更明确的异常（这里选择返回 0 以符合常见约定）。\n\n### Bug 2：`find_max` 函数中当 `nums` 为空时返回错误值\n- **问题**：当传入空列表 `[]` 时，`m` 初始化为 0，但循环不会执行，直接返回 0。然而，空列表没有最大值，返回 0 是误导性的（例如输入 `[-5]` 时，`m=0` 会大于 `-5`，导致错误）。\n- **修复**：在遍历前检查列表是否为空，若为空则返回 `None` 或抛出异常（这里选择返回 `None` 以明确表示无最大值）。\n\n### Bug 3：`find_max` 函数中初始值 `m` 的选择不当\n- **问题**：即使列表非空，若所有元素都是负数（如 `[-1, -2, -3]`），初始值 `m = 0` 会导致 `n > m` 永远为假，最终返回 0 而非真正的最大值 `-1`。\n- **修复**：将初始值 `m` 设为列表中的第一个元素，确保能正确比较。\n\n---\n\n### 修复后的完整代码：\n\n```python\ndef average(nums):\n    if not nums:\n        return 0  # 或 raise ValueError("Cannot compute average of empty list")\n    total = 0\n    for i in range(len(nums)):\n        total += nums[i]\n    return total / len(nums)\n\ndef find_max(nums):\n    if not nums:\n        return None  # 或 raise ValueError("Cannot find max of empty list")\n    m = nums[0]\n    for n in nums:\n        if n > m:\n            m = n\n    return m\n\ndef main():\n    data = [1, 2, 3]\n    print(average(data))\n    print(find_max([]))  # 现在会安全地输出 None，而不是报错或返回错误值\n\nif __name__ == "__main__":\n    main()\n```\n\n### 验证修复：\n- `average([1, 2, 3])` → 输出 `2.0`\n- `average([])` → 输出 `0`（可根据需求调整）\n- `find_max([1, 2, 3])` → 输出 `3`\n- `find_max([-1, -2, -3])` → 输出 `-1`\n- `find_max([])` → 输出 `None`\n\n这样既避免了运行时错误，又保证了逻辑的正确性。')))
print("RESULT::" + _j.dumps(_res, ensure_ascii=False))
