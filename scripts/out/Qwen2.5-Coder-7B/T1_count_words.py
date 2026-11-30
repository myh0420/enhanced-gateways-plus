import re
from collections import Counter

def count_words(text):
    words = re.findall(r'\b\w+\b', text.lower())
    word_count = Counter(words)
    return dict(sorted(word_count.items(), key=lambda item: item[1], reverse=True))