"""D17 proof through nginx: a Redis wipe must not hand out a fresh quota.

setup  -> 12 of 20 requests succeed, then wait for the worker to flush them
down   -> after you stop the worker and FLUSHALL Redis: expect 503
finish -> after you restart the worker: exactly 8 more succeed, then 429 quota_exceeded
"""

import json
import sys
import time
import uuid
from pathlib import Path

from smoke_limit import ADMIN, call

STATE = Path(".smoke_wipe.json")
QUOTA, FIRST = 20, 12


def _token() -> str:
    return str(json.loads(STATE.read_text())["token"])


def setup() -> int:
    if not ADMIN:
        print("set ADMIN_TOKEN first")
        return 2
    suffix = uuid.uuid4().hex[:8]
    plan_body = {
        "name": f"wipe-{suffix}",
        "rate_limit_per_second": 1000,
        "burst": 1000,
        "monthly_quota": QUOTA,
    }
    _, plan = call("POST", "/admin/plans", ADMIN, plan_body)
    _, org = call("POST", "/admin/orgs", ADMIN, {"name": f"wipe-{suffix}", "plan_id": plan["id"]})
    _, key = call("POST", f"/admin/orgs/{org['id']}/keys", ADMIN, {"label": "wipe"})
    token = str(key["api_key"])
    STATE.write_text(json.dumps({"token": token}))
    codes = [call("GET", "/v1/quote", token)[0] for _ in range(FIRST)]
    time.sleep(3)  # let the worker flush these to Postgres
    ok = codes == [200] * FIRST
    print(f"setup: {FIRST} requests -> {set(codes)}  {'PASS' if ok else 'FAIL'}")
    print("next: docker compose stop worker, then: docker compose exec redis redis-cli FLUSHALL")
    return 0 if ok else 1


def down() -> int:
    status, body = call("GET", "/v1/quote", _token())
    ok = status == 503 and body.get("error") == "service_unavailable"
    print(f"down: status {status}  {'PASS (fail closed)' if ok else 'FAIL'}")
    print("next: docker compose start worker")
    return 0 if ok else 1


def finish() -> int:
    time.sleep(3)  # worker tick rebuilds the counters
    token = _token()
    results = [call("GET", "/v1/quote", token) for _ in range(QUOTA - FIRST + 2)]
    codes = [status for status, _ in results]
    expected = [200] * (QUOTA - FIRST) + [429] * 2
    ok = codes == expected and results[-1][1].get("error") == "quota_exceeded"
    print(f"finish: {codes}  {'PASS (no fresh quota after the wipe)' if ok else 'FAIL'}")
    return 0 if ok else 1


if __name__ == "__main__":
    phases = {"setup": setup, "down": down, "finish": finish}
    if len(sys.argv) != 2 or sys.argv[1] not in phases:
        print("usage: python scripts/smoke_wipe.py setup|down|finish")
        sys.exit(2)
    sys.exit(phases[sys.argv[1]]())
