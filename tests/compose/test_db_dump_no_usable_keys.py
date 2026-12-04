from __future__ import annotations

from sqlalchemy import inspect, select
from sqlalchemy.orm import Session, sessionmaker

from app.core.keys import KEY_TAG, generate_key, hash_secret, parse_key, verify_key
from app.models.api_key import ApiKey
from app.models.org import Org
from app.models.plan import Plan


def _dump_table_values(session_factory: sessionmaker[Session]) -> list[str]:
    """Simulate a raw SQL dump of every column in every row of api_keys."""
    with session_factory() as db:
        rows = db.scalars(select(ApiKey)).all()
        columns = [c.key for c in inspect(ApiKey).mapper.column_attrs]
        dumped: list[str] = []
        for row in rows:
            for col in columns:
                val = getattr(row, col)
                if val is not None:
                    dumped.append(str(val))
        return dumped


def test_db_dump_no_usable_keys(session_factory: sessionmaker[Session]) -> None:
    """G-2 (T-01): A full dump of api_keys contains no plaintext secret and
    cannot be recombined into a usable key."""
    generated = generate_key()
    parsed = parse_key(generated.full_key)
    assert parsed is not None
    _, secret = parsed

    with session_factory() as db:
        plan = Plan(
            name="g2-plan",
            rate_limit_per_second=10,
            burst=20,
            monthly_quota=1000,
        )
        db.add(plan)
        db.flush()

        org = Org(name="g2-org", plan_id=plan.id)
        db.add(org)
        db.flush()

        row = ApiKey(
            org_id=org.id,
            prefix=generated.prefix,
            key_hash=generated.key_hash,
            label="g2-test",
        )
        db.add(row)
        db.commit()
        db.refresh(row)
        row_id, row_prefix, row_hash = row.id, row.prefix, row.key_hash

    dumped_values = _dump_table_values(session_factory)
    dumped_blob = "\n".join(dumped_values)

    # 1. Plaintext secret and full key never appear anywhere in the DB dump.
    assert secret not in dumped_blob
    assert generated.full_key not in dumped_blob

    # 2. Sanity check: the real key verifies against the stored hash.
    assert verify_key(generated.full_key, row_hash) is True

    # 3. Replaying any dumped value or obvious recombination fails verification.
    candidates = [
        *dumped_values,
        f"{KEY_TAG}_{row_prefix}_{row_hash}",
        f"{KEY_TAG}_{row_prefix}_{row_prefix}",
        f"{KEY_TAG}_{row_prefix}_{row_id}",
    ]
    for candidate in candidates:
        assert verify_key(candidate, row_hash) is False

    # 4. Without the pepper, hashing the real secret cannot reproduce key_hash.
    assert hash_secret(secret, pepper=b"wrong-pepper") != row_hash
