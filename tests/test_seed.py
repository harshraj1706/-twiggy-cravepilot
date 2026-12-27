"""Dataset validation and idempotent seed tests."""

from __future__ import annotations

from sqlalchemy import select

from app.store import Database, Dish, Restaurant, seed_database
from app.config import Settings


def test_seed_counts_and_integrity(seeded_db: Database, test_settings: Settings) -> None:
    with seeded_db.session() as sess:
        restaurants = sess.execute(select(Restaurant)).scalars().all()
        dishes = sess.execute(select(Dish)).scalars().all()
        closed = [r.id for r in restaurants if not r.is_open]
        spice_zero = [d.id for d in dishes if d.spice_level == 0]

        assert len(restaurants) == 120
        assert len(dishes) == 3000
        assert len(closed) == 9
        assert set(closed) == {"R013", "R026", "R039", "R052", "R065", "R078", "R091", "R104", "R117"}
        assert len(spice_zero) == 430

        # Duplicate dish names at R085 must remain distinct by ID
        r85_dupes = sess.execute(
            select(Dish).where(Dish.id.in_(["D2111", "D2114", "D2120"]))
        ).scalars().all()
        prices = {d.id: d.price for d in r85_dupes}
        assert prices == {"D2111": 409, "D2114": 272, "D2120": 341}
        assert len({d.name for d in r85_dupes}) == 1

    # Idempotent re-seed skips cleanly
    stats = seed_database(seeded_db, test_settings.dataset_dir, force=False)
    assert stats["restaurants"] == 120
    assert stats["dishes"] == 3000
    assert stats["skipped"] is True
