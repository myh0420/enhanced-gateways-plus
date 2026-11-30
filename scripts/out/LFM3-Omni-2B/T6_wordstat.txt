import argparse
import sys
import re

def main():
    parser = argparse.ArgumentParser(description='统计文件行数、词数及最常见词')
    parser.add_argument('file', help='文件路径')
    args = parser.parse_args()

    if not os.path.exists(args.file):
        print(f"Error: 文件 {args.file} 不存在", file=sys.stderr)
        sys.exit(1)

    with open(args.file, 'r', encoding='utf-8') as f:
        lines = f.readlines()

    total_lines = len(lines)
    total_words = sum(len(line.split()) for line in lines)

    words = [line.split() for line in lines]
    word_counts = {}
    for word in words:
        word = word.lower()
        word_counts[word] = word_counts.get(word, 0) + 1

    top3 = sorted(word_counts.items(), key=lambda x: x[1], reverse=True)[:3]
    top_words = [word for word, count in top3]

    print(f"lines={total_lines} / words={total_words} / top={top_words}")

if __name__ == '__main__':
    main()