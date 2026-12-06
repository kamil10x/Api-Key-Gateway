from __future__ import annotations

import threading
import time
from collections import Counter
from collections.abc import Callable

import httpx
import pytest

from tests.compose.conftest import ADMIN_TOKEN, Tenant

pytestmark = pytest.mark.compose


def test_rotation_no_downtime_under_load(
    http: httpx.Client, make_tenant: Callable[..., Tenant]
) -> None:
    tenant = make_tenant(quota=500, rate=1000, burst=1000)
    admin = {"Authorization": f"Bearer {ADMIN_TOKEN}"}

    # Look up the initial key id via a fresh key creation on the same org
    created = http.post(f"/admin/orgs/{tenant.org_id}/keys", headers=admin, json={})
    created.raise_for_status()
    old_key_id = str(created.json()["key_id"])
    old_api_key = str(created.json()["api_key"])

    stop = threading.Event()
    old_counts: Counter[int] = Counter()
    new_counts: Counter[int] = Counter()
    new_api_key: list[str] = []

    def _caller() -> None:
        while not stop.is_set():
            is_new = bool(new_api_key)
            key = new_api_key[0] if is_new else old_api_key
            r = http.get("/v1/quote", headers={"Authorization": f"Bearer {key}"})
            if is_new:
                new_counts[r.status_code] += 1
            else:
                old_counts[r.status_code] += 1
            time.sleep(0.01)

    worker = threading.Thread(target=_caller, daemon=True)
    worker.start()

    try:
        # Let traffic flow on the old key
        time.sleep(0.3)

        # Rotate while traffic is live
        rot = http.post(f"/admin/keys/{old_key_id}/rotate", headers=admin, json={})
        assert rot.status_code == 201, rot.text
        replacement = str(rot.json()["api_key"])

        # Keep hitting with the old key during the grace window
        time.sleep(0.3)

        # Cut over client to the new key
        new_api_key.append(replacement)
        time.sleep(0.3)
    finally:
        stop.set()
        worker.join(timeout=10)

    print(f"\n[rotation] old_key={dict(old_counts)} new_key={dict(new_counts)}")
    assert old_counts[200] > 0
    assert new_counts[200] > 0
    assert set(old_counts.keys()) == {200}, f"Failures on old key during grace: {old_counts}"
    assert set(new_counts.keys()) == {200}, f"Failures on new key after cutover: {new_counts}"
