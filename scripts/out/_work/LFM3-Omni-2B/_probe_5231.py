def longest_palindrome(s):
    if not s:
        return ""
    n = len(s)
    max_len = 0
    start = 0
    for i in range(n):
        # odd length palindrome centered at i
        l, r = i, i
        while l >= 0 and r < n and s[l] == s[r]:
            l -= 1
            r += 1
        len1 = r - l - 1
        if len1 > max_len:
            max_len = len1
            start = l + 1
        # even length palindrome centered between i and i+1
        l, r = i, i + 1
        while l >= 0 and r < n and s[l] == s[r]:
            l -= 1
            r += 1
        len2 = r - l - 1
        if len2 > max_len:
            max_len = len2
            start = l + 1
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
