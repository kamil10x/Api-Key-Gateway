# scripts/smoke_plan.py
"""D19 proof through Compose: /usage numbers and an immediate plan change.

Run (cmd):  set ADMIN_TOKEN=... & python scripts\\smoke_plan.py
"""

import json
import os
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BASE = os.environ.get("BASE_URL", "http://localhost:8080")
ADMIN = os.environ.get("ADMIN_TOKEN", "")
failures = 0


def call(method: str, path: str, token: str, body: dict[str, Any] | None = None) -> tuple[int, Any]:
    data = None if body is None else json.dumps(body).encode()
    headers = {"Authorization": f"Bearer {token}"}
    if data:
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(BASE + path, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, json.loads(resp.read() or b"null")
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read() or b"null")


def check(label: str, ok: bool, detail: object = "") -> None:
    global failures
    print(("PASS " if ok else "FAIL ") + label, detail if not ok else "")
    failures += 0 if ok else 1


def make_plan(name: str, quota: int) -> str:
    status, body = call(
        "POST",
        "/admin/plans",
        ADMIN,
        {"name": name, "rate_limit_per_second": 100, "burst": 200, "monthly_quota": quota},
    )
    assert status == 201, body
    return str(body["id"])


suffix = str(int(time.time()))
small, large, tiny = (
    make_plan(f"{n}-{suffix}", q) for n, q in (("small", 50), ("large", 200), ("tiny", 20))
)
_, org = call("POST", "/admin/orgs", ADMIN, {"name": f"smoke-{suffix}", "plan_id": small})
_, created = call("POST", f"/admin/orgs/{org['id']}/keys", ADMIN, {})
key = created["api_key"]

codes = [call("GET", "/v1/quote", key)[0] for _ in range(30)]
check("30 quote requests all 200", codes == [200] * 30, codes)

_, usage = call("GET", "/usage", key)
check(
    "usage: quota 50, used 30, remaining 20",
    (usage["quota"], usage["used"], usage["remaining"]) == (50, 30, 20),
    usage,
)

status, _ = call("PUT", f"/admin/orgs/{org['id']}/plan", ADMIN, {"plan_id": large})
_, usage = call("GET", "/usage", key)
check(
    "upgrade: quota 200, used 30 carried over, remaining 170",
    status == 200 and (usage["quota"], usage["used"], usage["remaining"]) == (200, 30, 170),
    usage,
)

call("PUT", f"/admin/orgs/{org['id']}/plan", ADMIN, {"plan_id": tiny})
status, body = call("GET", "/v1/quote", key)
check(
    "downgrade below usage: next quote is 429 quota_exceeded",
    status == 429 and body["error"] == "quota_exceeded",
    (status, body),
)
_, usage = call("GET", "/usage", key)
check(
    "usage not metered: used still 30, remaining 0",
    (usage["used"], usage["remaining"]) == (30, 0),
    usage,
)

_, admin_view = call("GET", f"/usage?org_id={org['id']}", ADMIN)
check("operator view matches customer view", admin_view["used"] == usage["used"], admin_view)

for _ in range(15):  # wait for the worker flush
    _, usage = call("GET", "/usage?granularity=day", key)
    if usage["series"] and sum(p["count"] for p in usage["series"]) == 30:
        break
    time.sleep(1)
check(
    "series total equals 30 after the worker flush",
    bool(usage["series"]) and sum(p["count"] for p in usage["series"]) == 30,
    usage.get("series"),
)

print("PASS" if failures == 0 else f"{failures} FAILED")
sys.exit(1 if failures else 0)
