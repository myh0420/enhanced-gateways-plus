def longest_palindrome(s):
    if not s:
        return ""
    
    def expand_around_center(left, right):
        while left >= 0 and right < len(s) and s[left] == s[right]:
            left -= 1
            right += 1
        return left + 1, right - 1
    
    start, end = 0, 0
    for i in range(len(s)):
        len1 = expand_around_center(i, i)[1] - expand_around_center(i, i)[0] + 1
        len2 = expand_around_center(i, i + 1)[1] - expand_around_center(i, i + 1)[0] + 1
        current_len = max(len1, len2)
        if current_len > end - start + 1:
            start, end = expand_around_center(i, i)[0] if len1 >= len2 else expand_around_center(i, i + 1)[0], \
                        expand_around_center(i, i)[1] if len1 >= len2 else expand_around_center(i, i + 1)[1]
    
    return s[start:end + 1]