"""Error analysis, last step: count the categories you wrote in review.csv.

    python test/count_failures.py                    the newest results
    python test/count_failures.py path/to/review.csv
"""

import csv
import sys
from collections import Counter
from pathlib import Path


def count(path: Path) -> Counter:
    """Runs per category. Rows without a category are left out."""
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:  # Excel's plain "CSV" format
        text = raw.decode("cp1252", errors="replace")
    lines = text.splitlines(keepends=True)
    # Excel saves with ; in some countries
    delimiter = ";" if lines and lines[0].count(";") > lines[0].count(",") else ","
    rows = csv.DictReader(lines, delimiter=delimiter)
    return Counter(c for row in rows if (c := (row.get("category") or "").strip().lower()))


if __name__ == "__main__":
    found = sorted((Path(__file__).resolve().parent / "results").glob("*/review.csv"))
    path = Path(sys.argv[1]) if len(sys.argv) > 1 else found[-1] if found else None
    if path is None:
        sys.exit("No results yet. Run test/run_evals.py first.")
    print(path)
    for category, number in count(path).most_common():
        print(f"{number:4}  {category}")
