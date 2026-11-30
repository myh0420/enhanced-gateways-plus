import argparse
import sys
from collections import Counter

def main():
    parser = argparse.ArgumentParser(description="统计文件行数、词数和出现频率最高的词")
    parser.add_argument("file", help="要统计的文件路径")
    args = parser.parse_args()

    try:
        with open(args.file, 'r', encoding='utf-8') as f:
            lines = f.readlines()
    except FileNotFoundError:
        print(f"Error: File '{args.file}' not found.", file=sys.stderr)
        sys.exit(1)
    except Exception as e:
        print(f"Error reading file: {e}", file=sys.stderr)
        sys.exit(1)

    total_lines = len(lines)
    all_words = []
    for line in lines:
        words = line.split()
        all_words.extend(words)

    total_words = len(all_words)
    word_counts = Counter(word.lower() for word in all_words)
    top_words = word_counts.most_common(3)

    print(f"lines={total_lines} / words={total_words} / top=")
    for word, count in top_words:
        print(f"{word}:{count}", end=",")
    print()

if __name__ == "__main__":
    main()