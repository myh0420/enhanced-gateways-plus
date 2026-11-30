def count_words(text):
    import re
    words = re.findall(r'[a-zA-Z]+', text.lower())
    freq = {}
    for w in words:
        freq[w] = freq.get(w, 0) + 1
    return dict(sorted(freq.items(), key=lambda x: -x[1]))