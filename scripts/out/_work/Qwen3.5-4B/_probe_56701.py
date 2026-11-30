import re
from collections import Counter

def count_words(text):
    text = text.lower()
    words = re.findall(r'\b\w+\b', text)
    word_counts = Counter(words)
    return dict(word_counts.most_common())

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
