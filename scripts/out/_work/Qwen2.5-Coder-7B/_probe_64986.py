def average(nums):
    total = 0
    for i in range(len(nums)):
        total += nums[i]
    return total / len(nums)

def find_max(nums):
    if not nums:
        return None  # 或者抛出异常，例如：raise ValueError("The list is empty")
    m = nums[0]
    for n in nums:
        if n > m:
            m = n
    return m

def main():
    data = [1, 2, 3]
    print(average(data))
    max_value = find_max([])
    if max_value is not None:
        print(max_value)
    else:
        print("The list is empty")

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
    bool(__import__("re").search(r"(除以零|除零|zero.?division|len\(nums\)\s*==\s*0|空列表)", ' 这段 Python 代码有三个 bug。以下是逐个指出并给出修复后的完整代码：\n\n1. **bug1**: 在 `find_max` 函数中，当传入的列表为空时，函数会返回 `0`，这可能会导致不正确的结果。应该返回 `None` 或者抛出一个异常。\n2. **bug2**: 在 `find_max` 函数中，初始值 `m` 应该设置为列表的第一个元素，而不是 `0`，以确保在列表为空时不会引发错误。\n3. **bug3**: 在 `main` 函数中，调用 `find_max([])` 时，应该处理可能的 `None` 返回值，以避免程序崩溃。\n\n修复后的完整代码如下：\n\n```python\ndef average(nums):\n    total = 0\n    for i in range(len(nums)):\n        total += nums[i]\n    return total / len(nums)\n\ndef find_max(nums):\n    if not nums:\n        return None  # 或者抛出异常，例如：raise ValueError("The list is empty")\n    m = nums[0]\n    for n in nums:\n        if n > m:\n            m = n\n    return m\n\ndef main():\n    data = [1, 2, 3]\n    print(average(data))\n    max_value = find_max([])\n    if max_value is not None:\n        print(max_value)\n    else:\n        print("The list is empty")\n\nif __name__ == "__main__":\n    main()\n```\n\n在这个修复后的代码中：\n- `find_max` 函数在列表为空时返回 `None`。\n- `main` 函数在调用 `find_max([])` 时检查返回值是否为 `None`，并根据情况进行处理。', __import__("re").I)),
    bool(__import__("re").search(r"(负数|nums\[0\]|第一个元素)", ' 这段 Python 代码有三个 bug。以下是逐个指出并给出修复后的完整代码：\n\n1. **bug1**: 在 `find_max` 函数中，当传入的列表为空时，函数会返回 `0`，这可能会导致不正确的结果。应该返回 `None` 或者抛出一个异常。\n2. **bug2**: 在 `find_max` 函数中，初始值 `m` 应该设置为列表的第一个元素，而不是 `0`，以确保在列表为空时不会引发错误。\n3. **bug3**: 在 `main` 函数中，调用 `find_max([])` 时，应该处理可能的 `None` 返回值，以避免程序崩溃。\n\n修复后的完整代码如下：\n\n```python\ndef average(nums):\n    total = 0\n    for i in range(len(nums)):\n        total += nums[i]\n    return total / len(nums)\n\ndef find_max(nums):\n    if not nums:\n        return None  # 或者抛出异常，例如：raise ValueError("The list is empty")\n    m = nums[0]\n    for n in nums:\n        if n > m:\n            m = n\n    return m\n\ndef main():\n    data = [1, 2, 3]\n    print(average(data))\n    max_value = find_max([])\n    if max_value is not None:\n        print(max_value)\n    else:\n        print("The list is empty")\n\nif __name__ == "__main__":\n    main()\n```\n\n在这个修复后的代码中：\n- `find_max` 函数在列表为空时返回 `None`。\n- `main` 函数在调用 `find_max([])` 时检查返回值是否为 `None`，并根据情况进行处理。')))
print("RESULT::" + _j.dumps(_res, ensure_ascii=False))
