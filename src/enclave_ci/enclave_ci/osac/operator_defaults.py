"""Compare defaults for a named operator between two Git revisions.

Read the committed YAML directly from each revision. Normalize only the matching
entries so comments, mapping key order, and unrelated operators do not affect
the workflow's run-e2e output.
"""

import argparse
import json
import subprocess
import sys

import yaml

OPERATOR_DEFAULTS_PATH = "defaults/operators.yaml"


def _operator_entries(revision: str, operator: str) -> str:
    """Normalize entries for the named operator, treating a missing file as empty."""
    path = OPERATOR_DEFAULTS_PATH
    if not subprocess.check_output(["git", "ls-tree", revision, "--", path]):
        return "[]"

    blob = subprocess.check_output(["git", "cat-file", "blob", f"{revision}:{path}"])
    entries = yaml.safe_load(blob)["operators"]
    matching_entries = [entry for entry in entries if entry["name"] == operator]
    return json.dumps(matching_entries, sort_keys=True)


def main() -> None:
    """Write the GitHub Actions output for the base and head revisions."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--operator",
        required=True,
        help=f"Exact operator name in {OPERATOR_DEFAULTS_PATH}",
    )
    parser.add_argument("base", help="PR merge-base revision")
    parser.add_argument("head", help="PR head revision")
    args = parser.parse_args()

    changed = _operator_entries(args.base, args.operator) != _operator_entries(
        args.head, args.operator
    )
    sys.stdout.write(f"run-e2e={str(changed).lower()}\n")


if __name__ == "__main__":
    main()
