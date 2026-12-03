"""D18 proof through nginx (2 instances): rotation, immediate revocation, one-winner rotation,
and the request path surviving a Postgres outage.

main -> rotate with a 4 s grace (zero failures), old key 401 after it, revoke is immediate,
        10 concurrent rotates give exactly one 201
nodb -> run while Postgres is stopped: the quote path still serves 200
"""

import collections
import json
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from smoke_limit import ADMIN, call

STATE = Path(".smoke_keys.json")
GRACE = 4


def quote(token: str) -> int:
    return call("GET", "/v1/quote", token)[0]


def make_key(org_id: str) -> tuple[str, str]:
    _, key = call("POST", f"/admin/orgs/{org_id}/keys", ADMIN or "", {"label": "keys"})
    return str(key["key_id"]), str(key["api_key"])


def main_phase() -> int:
    if not ADMIN:
        print("set ADMIN_TOKEN first")
        return 2
    suffix = uuid.uuid4().hex[:8]
    plan_body = {
        "name": f"keys-{suffix}",
        "rate_limit_per_second": 1000,
        "burst": 1000,
        "monthly_quota": 100_000,
    }
    _, plan = call("POST", "/admin/plans", ADMIN, plan_body)
    _, org = call("POST", "/admin/orgs", ADMIN, {"name": f"keys-{suffix}", "plan_id": plan["id"]})
    org_id = str(org["id"])

    # 1. rotation: both keys work during the grace window, the old one stops right after it
    old_id, old_token = make_key(org_id)
    ok = quote(old_token) == 200
    start = time.monotonic()
    status, rot = call("POST", f"/admin/keys/{old_id}/rotate", ADMIN, {"grace_seconds": GRACE})
    ok = ok and status == 201
    new_token = str(rot["api_key"])
    codes: list[int] = []
    while time.monotonic() - start < GRACE - 1.5:
        codes += [quote(old_token), quote(new_token)]
    no_failures = set(codes) == {200}
    time.sleep(max(0.0, GRACE + 0.5 - (time.monotonic() - start)))
    after = (quote(old_token), quote(new_token))
    rotation_ok = ok and no_failures and after == (401, 200)
    print(
        f"rotation: {len(codes)} requests during grace -> {set(codes)}; "
        f"after grace old/new = {after}  {'PASS' if rotation_ok else 'FAIL'}"
    )

    # 2. revocation is immediate on both instances
    rev_id, rev_token = make_key(org_id)
    before = quote(rev_token)
    t0 = time.monotonic()
    rev_status, _ = call("POST", f"/admin/keys/{rev_id}/revoke", ADMIN)
    results = [quote(rev_token) for _ in range(40)]  # nginx alternates app1 and app2
    elapsed = time.monotonic() - t0
    revoke_ok = before == 200 and rev_status == 200 and set(results) == {401}
    print(
        f"revoke: 40 requests right after the revoke -> {set(results)} "
        f"in {elapsed:.2f}s  {'PASS' if revoke_ok else 'FAIL'}"
    )

    # 3. concurrent rotations: exactly one winner
    race_id, _ = make_key(org_id)
    with ThreadPoolExecutor(max_workers=10) as pool:
        raced = list(
            pool.map(
                lambda _: call(
                    "POST", f"/admin/keys/{race_id}/rotate", ADMIN, {"grace_seconds": 60}
                ),
                range(10),
            )
        )
    counts = collections.Counter(status for status, _ in raced)
    race_ok = counts[201] == 1 and counts[409] == 9
    print(f"concurrent rotate: {dict(counts)}  {'PASS' if race_ok else 'FAIL'}")

    STATE.write_text(json.dumps({"token": new_token}))
    print("next: docker compose stop postgres, then: python scripts/smoke_keys.py nodb")
    return 0 if (rotation_ok and revoke_ok and race_ok) else 1


def nodb_phase() -> int:
    token = str(json.loads(STATE.read_text())["token"])
    codes = [quote(token) for _ in range(20)]
    ok = codes == [200] * 20
    print(f"nodb: 20 requests with Postgres stopped -> {set(codes)}  {'PASS' if ok else 'FAIL'}")
    print("next: redis-cli XLEN usage:events (about 20), then docker compose start postgres")
    return 0 if ok else 1


if __name__ == "__main__":
    phases = {"main": main_phase, "nodb": nodb_phase}
    if len(sys.argv) != 2 or sys.argv[1] not in phases:
        print("usage: python scripts/smoke_keys.py main|nodb")
        sys.exit(2)
    sys.exit(phases[sys.argv[1]]())
