import re
from collections import Counter

def count_words(text):
    words = re.findall(r'\b\w+\b', text.lower())
    word_count = Counter(words)
    return dict(sorted(word_count.items(), key=lambda item: item[1], reverse=True))

import json as _j
_cases = [
    ("Hello, hello! WORLD world world. a", {"world":3,"hello":2,"a":1}),
    ("One two two THREE three three!", {"three":3,"two":2,"one":1}),
]
_out = []
for _s, _exp in _cases:
    try:
        _got = count_words(_s)
        _out.append({"got": _got, "exp": _exp, "ok": _got == _exp})
    except Exception as _e:
        _out.append({"err": str(_e), "ok": False})
print("RESULT::" + _j.dumps(_out, ensure_ascii=False))
