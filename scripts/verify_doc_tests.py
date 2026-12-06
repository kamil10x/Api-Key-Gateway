"""Check that every test named in the docs exists in the suite.

Usage (from the repository root):  python scripts/verify_doc_tests.py

Collects all tests (including the Compose ones, without running them) and reports any
`test_...` name used in DESIGN.md or THREAT_MODEL.md that pytest cannot find. A missing
name means the doc claims a test that does not exist: write the test or fix the doc.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

DOCS = ("DESIGN.md", "THREAT_MODEL.md")
NOT_APPLICABLE = {"test_pepper_version_rotation"}  # out of scope by decision D-25


def collected_tests() -> str:
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", "-m", "compose or not compose"],
        capture_output=True,
        text=True,
        check=False,
    )
    if proc.returncode not in (0, 5):
        sys.stderr.write(proc.stdout + proc.stderr)
        raise SystemExit("pytest collection failed")
    return proc.stdout


def main() -> int:
    suite = collected_tests()
    names: dict[str, set[str]] = {}
    for doc in DOCS:
        path = Path(doc)
        if not path.exists():
            continue
        for name in re.findall(r"`(test_\w+)`", path.read_text(encoding="utf-8")):
            names.setdefault(name, set()).add(doc)

    missing = sorted(n for n in names if n not in NOT_APPLICABLE and n not in suite)
    print(f"{len(names)} test names in the docs, {len(missing)} not found in the suite")
    for name in missing:
        print(f"  MISSING  {name}   (named in {', '.join(sorted(names[name]))})")
    return 1 if missing else 0


if __name__ == "__main__":
    sys.exit(main())
