"""Run the G-2 proof (DB dump contains no usable keys) and save the output as evidence.

cmd:  python scripts\\run_g2.py
"""

import datetime
import subprocess
import sys
from pathlib import Path

OUT = Path("docs/evidence/g2_db_dump_no_usable_keys.txt")
TEST_PATH = "tests/compose/test_db_dump_no_usable_keys.py"


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def main() -> int:
    tests = run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-m",
            "compose",
            TEST_PATH,
            "-s",
            "-v",
            "-p",
            "no:cacheprovider",
        ]
    )
    stamp = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        f"G-2 DB dump no usable keys, {stamp}\n\n"
        f"$ pytest {TEST_PATH} -s -v\n{tests.stdout}{tests.stderr}",
        encoding="utf-8",
    )
    print(tests.stdout[-2000:])
    print(f"saved to {OUT}")
    return tests.returncode


if __name__ == "__main__":
    sys.exit(main())
