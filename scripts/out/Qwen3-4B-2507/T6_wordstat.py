import argparse
import sys

def main():
    parser = argparse.ArgumentParser(description='Count lines, words, and top words in a file')
    parser.add_argument('file', help='Path to the input file')
    args = parser.parse_args()

    try:
        with open(args.file, 'r', encoding='utf-8') as f:
            content = f.read()
    except FileNotFoundError:
        sys.stderr.write(f"Error: File '{args.file}' not found.\n")
        sys.exit(1)

    lines = content.count('\n') + 1
    words = len(content.split())
    
    # Convert to lowercase and split by whitespace to count words
    words_lower = content.lower().split()
    word_count = {}
    for word in words_lower:
        # Remove punctuation (only spaces and newlines are considered in split)
        word = word.strip('.,!?";:()[]{}')
        if word:  # Only count non-empty words
            word_count[word] = word_count.get(word, 0) + 1
    
    # Get top 3 most frequent words
    sorted_words = sorted(word_count.items(), key=lambda x: x[1], reverse=True)
    top_words = [f"{word}:{count}" for word, count in sorted_words[:3]]
    
    print(f"lines={lines} / words={words} / top={','.join(top_words)}")

if __name__ == '__main__':
    main()