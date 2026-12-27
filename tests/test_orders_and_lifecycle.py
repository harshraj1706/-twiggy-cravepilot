"""Order lifecycle progression (0/15/35/60/90s), cancellation boundaries, and user isolation tests."""

from __future__ import annotations

import pytest

from app.commerce import cart as cart_svc
from app.commerce import checkout as checkout_svc
from app.commerce import orders as orders_svc
from app.commerce.errors import CommerceError
from app.config import Settings
from app.store import Database
from tests.conftest import MutableClock, create_user_with_profile


def _place_one(db: Database, settings: Settings, mclock: MutableClock, uid: str) -> str:
    clk = mclock.as_clock()
    with db.session() as sess:
        cart_svc.edit_cart(db, sess, clk, user_id=uid, dish_id="D2114", quantity=1)
        p = checkout_svc.preview_order(db, sess, clk, settings, user_id=uid)
        o = checkout_svc.place_order(db, sess, clk, settings, user_id=uid, confirmation_id=p["confirmation_id"])
        return o["order_id"]


def test_lifecycle_progression_and_cancel_too_late(
    seeded_db: Database, test_settings: Settings, mclock: MutableClock
) -> None:
    clk = mclock.as_clock()
    uid = create_user_with_profile(seeded_db, mclock, user_id="u-life", city="Bengaluru", diet="veg", budget=1000)
    oid = _place_one(seeded_db, test_settings, mclock, uid)

    with seeded_db.session() as sess:
        assert orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=uid, order_id=oid)["status"] == "PLACED"
        mclock.advance(seconds=15)
        assert orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=uid, order_id=oid)["status"] == "ACCEPTED"
        mclock.advance(seconds=20)
        assert orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=uid, order_id=oid)["status"] == "PREPARING"
        with pytest.raises(CommerceError) as exc:
            orders_svc.cancel_order(seeded_db, sess, clk, test_settings, user_id=uid, order_id=oid)
        assert exc.value.code == "TOO_LATE"
        mclock.advance(seconds=25)
        assert orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=uid, order_id=oid)["status"] == "OUT_FOR_DELIVERY"
        mclock.advance(seconds=30)
        assert orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=uid, order_id=oid)["status"] == "DELIVERED"


def test_cancel_idempotent_and_foreign_indistinguishable(
    seeded_db: Database, test_settings: Settings, mclock: MutableClock
) -> None:
    clk = mclock.as_clock()
    owner = create_user_with_profile(seeded_db, mclock, user_id="u-own", city="Bengaluru", diet="veg", budget=1000)
    other = create_user_with_profile(seeded_db, mclock, user_id="u-oth", city="Bengaluru", diet="veg", budget=1000)
    oid = _place_one(seeded_db, test_settings, mclock, owner)

    with seeded_db.session() as sess:
        with pytest.raises(CommerceError) as e_foreign:
            orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=other, order_id=oid)
        with pytest.raises(CommerceError) as e_unknown:
            orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=other, order_id="ORD-NONEXISTENT")
        assert e_foreign.value.code == e_unknown.value.code == "ORDER_NOT_FOUND"
        assert e_foreign.value.message == e_unknown.value.message

        # Cancel in ACCEPTED
        mclock.advance(seconds=16)
        c1 = orders_svc.cancel_order(seeded_db, sess, clk, test_settings, user_id=owner, order_id=oid)
        assert c1["status"] == "CANCELLED" and c1["already_cancelled"] is False
        # Repeated cancel is idempotent
        c2 = orders_svc.cancel_order(seeded_db, sess, clk, test_settings, user_id=owner, order_id=oid)
        assert c2["status"] == "CANCELLED" and c2["already_cancelled"] is True
        # Remains CANCELLED even past 90s
        mclock.advance(seconds=120)
        assert orders_svc.track_order(seeded_db, sess, clk, test_settings, user_id=owner, order_id=oid)["status"] == "CANCELLED"
