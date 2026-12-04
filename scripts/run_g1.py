# scripts/run_g1.py
"""Run the G-1 proof against the running Compose stack and save the output as evidence.

cmd:  set ADMIN_TOKEN=<value from .env> & python scripts\\run_g1.py
"""

import datetime
import subprocess
import sys
from pathlib import Path

OUT = Path("docs/evidence/g1_multi_instance.txt")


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
            "tests/compose",
            "-s",
            "-v",
            "-p",
            "no:cacheprovider",
        ]
    )
    stamp = datetime.datetime.now(datetime.UTC).isoformat(timespec="seconds")
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(
        f"G-1 through nginx, {stamp}\n\n$ docker compose ps\n{ps.stdout}\n"
        f"$ pytest -m compose tests/compose\n{tests.stdout}{tests.stderr}",
        encoding="utf-8",
    )
    print(tests.stdout[-2000:])
    print(f"saved to {OUT}")
    return tests.returncode


if __name__ == "__main__":
    sys.exit(main())
