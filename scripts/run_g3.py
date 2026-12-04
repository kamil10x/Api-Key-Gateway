"""Run the G-3 chaos proofs against the running Compose stack and save evidence.

cmd:  set ADMIN_TOKEN=<value from .env> & python scripts\\run_g3.py
"""

import datetime
import subprocess
import sys
from pathlib import Path

OUT = Path("docs/evidence/g3_chaos.txt")
TEST_PATH = "tests/compose/test_g3_chaos.py"


def run(cmd: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(cmd, capture_output=True, text=True, check=False)


def main() -> int:
    ps = run(["docker", "compose", "ps", "--format", "table {{.Service}}\t{{.Status}}\t{{.Ports}}"])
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
        f"G-3 chaos tests through nginx, {stamp}\n\n$ docker compose ps\n{ps.stdout}\n"
        f"$ pytest -m compose {TEST_PATH} -s -v\n{tests.stdout}{tests.stderr}",
        encoding="utf-8",
    )
    print(tests.stdout[-2500:])
    print(f"saved to {OUT}")
    return tests.returncode


if __name__ == "__main__":
    sys.exit(main())
