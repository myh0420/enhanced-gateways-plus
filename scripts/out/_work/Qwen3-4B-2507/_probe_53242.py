def longest_palindrome(s):
    if not s:
        return ""
    
    start = 0
    max_len = 1
    
    def expand_around_center(left, right):
        while left >= 0 and right < len(s) and s[left] == s[right]:
            left -= 1
            right += 1
        # 返回回文长度，实际长度是 right - left - 1
        return right - left - 1
    
    for i in range(len(s)):
        # 检查奇数长度回文（以 i 为中心）
        len1 = expand_around_center(i, i)
        # 检查偶数长度回文（以 i 和 i+1 为中心）
        len2 = expand_around_center(i, i + 1)
        # 取最大长度
        current_max = max(len1, len2)
        if current_max > max_len:
            max_len = current_max
            # 计算起始位置
            start = i - (current_max - 1) // 2
    
    return s[start:start + max_len]

import json as _j
_cases = [("babad",("bab","aba")),("cbbd","bb"),("a","a"),("aba","aba"),
          ("forgeeksskeegfor","geeksskeeg"),("ac",("a","c"))]
_out = []
for _s, _want in _cases:
    try:
        _got = longest_palindrome(_s)
    except Exception as _e:
        _out.append({"s":_s,"err":str(_e),"ok":False}); continue
    _ok = (_got == _want) if isinstance(_want, str) else (_got in _want)
    _out.append({"s":_s,"got":_got,"want":_want,"ok":_ok})
print("RESULT::" + _j.dumps(_out, ensure_ascii=False))
