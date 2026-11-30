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