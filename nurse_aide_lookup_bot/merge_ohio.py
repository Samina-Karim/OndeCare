import csv
import glob
import os

def merge_csv_files(input_folder="out", output_file="ohio_all.csv"):
    # Pattern to match all CSV files in the folder
    pattern = os.path.join(input_folder, "*.csv")
    csv_files = sorted(glob.glob(pattern))

    if not csv_files:
        print(f"No CSV files found in folder: {input_folder}")
        return

    print(f"Found {len(csv_files)} CSV files to merge.")

    # We’ll write the merged file in the same folder as the script
    with open(output_file, "w", newline="", encoding="utf-8") as outfile:
        writer = None

        for idx, file_path in enumerate(csv_files):
            print(f"Merging: {file_path}")
            with open(file_path, "r", newline="", encoding="utf-8") as infile:
                reader = csv.reader(infile)
                try:
                    header = next(reader)
                except StopIteration:
                    # Empty file, skip
                    continue

                if writer is None:
                    # First file: write header
                    writer = csv.writer(outfile)
                    writer.writerow(header)
                else:
                    # For subsequent files, assume the same header
                    # If headers differ and you want to check, you could compare here
                    pass

                # Write data rows
                for row in reader:
                    # Skip completely empty rows
                    if not any(field.strip() for field in row):
                        continue
                    writer.writerow(row)

    print(f"Merge complete! Output written to: {output_file}")


if __name__ == "__main__":
    # Adjust "out" if your folder is named differently
    merge_csv_files(input_folder="out", output_file="ohio_all.csv")
