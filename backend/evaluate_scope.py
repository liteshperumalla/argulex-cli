"""Offline, deterministic scope regression against the public opinion catalog."""
import argparse
import json
from pathlib import Path

from backend.authorities import matching_cases
from backend.research_scope import scope_reason

HERE = Path(__file__).resolve().parent
DEFAULT_CATALOG = HERE / "corpora/us-appellate-v4-azure/opinions"


def read_catalog(directory):
    cases = {
        path.parent.name: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(directory.glob("*/data.json"))
    }
    if not cases:
        raise ValueError("No opinion metadata found.")
    return cases


def evaluate(labels, cases):
    results = []
    for row in labels:
        matches = matching_cases(row["question"], cases)
        actual = scope_reason(row["question"], cases, matches)
        expected_case = row.get("case_id")
        passed = actual == row["expected"] and (not expected_case or expected_case in matches)
        results.append({"id": row["id"], "expected": row["expected"], "actual": actual, "passed": passed})
    return results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--opinions", type=Path, default=DEFAULT_CATALOG)
    parser.add_argument("--labels", type=Path, default=HERE / "scope_benchmark.json")
    args = parser.parse_args()
    try:
        cases = read_catalog(args.opinions)
        labels = json.loads(args.labels.read_text(encoding="utf-8"))
        rows = evaluate(labels, cases)
    except (OSError, ValueError, KeyError) as error:
        parser.error(str(error))
    for expected, label in ((True, "Abstention checks"), (False, "Pass-through checks")):
        group = [row for row in rows if (row["expected"] is not None) == expected]
        print(f"{label}: {sum(row['passed'] for row in group)}/{len(group)}")
    for row in rows:
        if not row["passed"]:
            print(f"FAILED {row['id']}: expected={row['expected']}, actual={row['actual']}")
    print(f"Catalog: {len(cases):,} opinions; no Azure or model calls.")
    return 0 if rows and all(row["passed"] for row in rows) else 1


if __name__ == "__main__":
    raise SystemExit(main())
