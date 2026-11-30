import re
from collections import Counter

def count_words(text):
    text = text.lower()
    words = re.findall(r'\b\w+\b', text)
    word_counts = Counter(words)
    return dict(word_counts.most_common())