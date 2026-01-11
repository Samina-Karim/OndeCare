from pathlib import Path
import argparse

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("input_file", type=Path)
    parser.add_argument("out_dir", type=Path)
    parser.add_argument("--max-chars", type=int, default=12000)
    args = parser.parse_args()

    if not args.input_file.exists():
        raise SystemExit(f"File not found: {args.input_file}")

    text = args.input_file.read_text(encoding="utf-8", errors="replace")

    args.out_dir.mkdir(parents=True, exist_ok=True)

    lines = text.splitlines(keepends=True)

    current = ""
    chunk_num = 1

    for line in lines:
        if len(current) + len(line) > args.max_chars:
            out_file = args.out_dir / f"chunk_{chunk_num:03d}.txt"
            out_file.write_text(current, encoding="utf-8")
            chunk_num += 1
            current = ""
        current += line

    if current:
        out_file = args.out_dir / f"chunk_{chunk_num:03d}.txt"
        out_file.write_text(current, encoding="utf-8")

    print(f"Done. Created {chunk_num} chunks in {args.out_dir}")

if __name__ == "__main__":
    main()
