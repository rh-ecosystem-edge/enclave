"""Compare quay-operator.version in the two defaults files supplied on stdin."""

import json
import sys

import yaml


def _quay_version(document: str) -> str:
    """Return the sole Quay Operator version from operator defaults."""
    operators = yaml.safe_load(document)["operators"]
    matches = [
        operator["version"]
        for operator in operators
        if operator["name"] == "quay-operator"
    ]
    if len(matches) != 1 or not isinstance(matches[0], str) or not matches[0]:
        raise ValueError("Expected one quay-operator with a version")
    return matches[0]


if __name__ == "__main__":
    files = json.load(sys.stdin)
    changed = _quay_version(files["before"]) != _quay_version(files["after"])
    sys.stdout.write(f"{str(changed).lower()}\n")
