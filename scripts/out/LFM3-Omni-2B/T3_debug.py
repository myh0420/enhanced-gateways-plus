下面先指出这段代码中的 **3 个 bug**，然后给出对应的 **修复后的完整代码**。

---

## 1️⃣ `average` 函数

| Bug | 描述 | 修复后的代码 |
|-----|------|--------------|
| **空列表除以 0** | 当传入空列表 `[]` 时，`len(nums)` 为 0，`total / len(nums)` 会产生 `ZeroDivisionError`。 | 添加空列表检查并返回 `0`（或返回 `None` 取决于需求）。 |
| **缺少类型提示** | 没有使用类型提示，代码可读性稍差。 | 使用 `def average(nums: list[int]) -> float:`。 |

**修复后的完整代码**

```python
def average(nums: list[int]) -> float:
    """返回 nums 列表的平均值。"""
    if not nums:                     # 空列表的情况
        return 0.0
    total = sum(nums)                # 简化写法，避免手动循环
    return total / len(nums)
```

> **说明**：`sum(nums)` 比手动 `total += nums[i]` 更简洁且更快；`if not nums` 直接判断空列表，防止除以零。

---

## 2️⃣ `find_max` 函数

| Bug | 描述 | 修复后的代码 |
|-----|------|--------------|
| **未处理空列表** | 当传入空列表 `[]` 时，`m` 保持为 0，返回 0，这在数学上不符合“最大值”的定义（通常应返回 `None` 或抛出异常）。 | 在循环开始前检查空列表并返回 `None`（或抛出 `ValueError`）。 |
| **缺少类型提示** | 没有使用类型提示，代码可读性稍差。 | 使用 `def find_max(nums: list[int]) -> int:`。 |

**修复后的完整代码**

```python
def find_max(nums: list[int]) -> int:
    """返回 nums 列表中的最大值。"""
    if not nums:                     # 空列表的情况
        return None                  # 或 raise ValueError("list is empty")
    m = nums[0]
    for n in nums:
        if n > m:
            m = n
    return m
```

> **说明**：`if not nums:` 直接判断空列表并返回 `None`，避免除以零或返回错误值；`return None` 符合“无最大值”的常见做法。

---

## 3️⃣ `main` 函数

| Bug | 描述 | 修复后的代码 |
|-----|------|--------------|
| **未处理空列表** | 当传入空列表 `[]`