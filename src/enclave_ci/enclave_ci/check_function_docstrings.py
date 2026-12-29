"""Require docstrings on every function in the project's Python sources."""

import ast
import subprocess
import sys
from pathlib import Path


def main() -> int:
    """Report missing or blank docstrings in Python files selected by Ruff."""
    files = subprocess.check_output(
        ["ruff", "check", "--show-files", "src/"], text=True
    )
    root = Path.cwd()
    failed = False
    for filename in files.splitlines():
        path = Path(filename)
        if path.suffix not in {".py", ".pyi"}:
            continue
        relative_path = path.relative_to(root)
        tree = ast.parse(path.read_bytes(), filename=str(relative_path))
        for node in ast.walk(tree):
            if (
                isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
                and not (ast.get_docstring(node) or "").strip()
            ):
                sys.stderr.write(
                    f"{relative_path}:{node.lineno}:{node.col_offset + 1}: "
                    f"Missing docstring for {node.name!r}\n"
                )
                failed = True
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
