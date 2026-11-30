import argparse
import sys
from collections import Counter

def main():
    parser = argparse.ArgumentParser(description='Process a file.')
    parser.add_argument('file', type=str, help='File path')
    args = parser.parse_args()

    try:
        with open(args.file, 'r') as file:
            lines = file.readlines()
            total_lines = len(lines)
            words = ' '.join(lines).split()
            total_words = len(words)
            word_counts = Counter(word.lower() for word in words)
            top_three = word_counts.most_common(3)

            print(f'lines={total_lines}')
            print(f'words={total_words}')
            print(f'top={",".join(f"{word}:{count}" for word, count in top_three)}')
    except FileNotFoundError:
        sys.stderr.write(f"Error: File '{args.file}' not found.\n")
        sys.exit(1)

if __name__ == "__main__":
    main()