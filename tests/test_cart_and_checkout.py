"""Cart transactional rules, negative checks, preview expiry, and ₹2,000 / ₹2,001 / ₹2,176 approval boundary tests."""

from __future__ import annotations

import threading

import pytest

from app.commerce import cart as cart_svc
from app.commerce import checkout as checkout_svc
from app.commerce.errors import CommerceError
from app.config import Settings
from app.store import Database, Dish
from tests.conftest import MutableClock, create_user_with_profile


def test_reject_allergen_diet_and_closed_restaurant(seeded_db: Database, mclock: MutableClock) -> None:
    uid = create_user_with_profile(
        seeded_db, mclock, user_id="u-neg", city="Bengaluru", diet="veg", allergens=["peanut"], budget=500
    )
    with seeded_db.session() as sess:
        # D0010 has peanut
        with pytest.raises(CommerceError) as exc1:
            cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D0010")
        assert exc1.value.code == "ALLERGEN_CONFLICT"

        # D0002 is nonveg
        with pytest.raises(CommerceError) as exc2:
            cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D0002")
        assert exc2.value.code == "DIET_VIOLATION"

        # Cart must still be empty after failed edits
        assert cart_svc.view_cart(seeded_db, sess, user_id=uid)["items"] == []

    # Even with nonveg & no allergens, closed R013 (D0301) must fail
    uid2 = create_user_with_profile(
        seeded_db, mclock, user_id="u-closed", city="Bengaluru", diet="nonveg", allergens=[], budget=500
    )
    with seeded_db.session() as sess:
        with pytest.raises(CommerceError) as exc3:
            cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid2, dish_id="D0301")
        assert exc3.value.code == "RESTAURANT_CLOSED"


def test_failed_edit_preserves_cart_and_single_restaurant_enforced(seeded_db: Database, mclock: MutableClock) -> None:
    uid = create_user_with_profile(
        seeded_db, mclock, user_id="u-keep", city="Bengaluru", diet="veg", allergens=[], budget=500
    )
    with seeded_db.session() as sess:
        c1 = cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D2114", quantity=1)
        assert c1["total"] == 272

        # Setting qty=2 would be ₹544 > ₹500 -> rejected, old qty=1 preserved!
        with pytest.raises(CommerceError) as exc:
            cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D2114", quantity=2, action="set")
        assert exc.value.code == "BUDGET_EXCEEDED"
        after = cart_svc.view_cart(seeded_db, sess, user_id=uid)
        assert after["items"][0]["quantity"] == 1
        assert after["total"] == 272

        # Adding dish from a different restaurant (R001 D0001) rejected!
        with pytest.raises(CommerceError) as exc2:
            cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D0001", quantity=1)
        assert exc2.value.code == "DIFFERENT_RESTAURANT"

        # Invalid quantities rejected before mutation (bool, 0, 100)
        for bad_q in (True, 0, 100, -1):
            with pytest.raises(CommerceError) as exc3:
                cart_svc.edit_cart(seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D2114", quantity=bad_q, action="set")
            assert exc3.value.code == "INVALID_QUANTITY"


def test_swap_d1815_to_d1819_at_r073(seeded_db: Database, mclock: MutableClock) -> None:
    uid = create_user_with_profile(
        seeded_db, mclock, user_id="u-swap", city="Bengaluru", diet="veg", allergens=[], budget=1000
    )
    with seeded_db.session() as sess:
        c1 = cart_svc.edit_cart(
            seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D1815", quantity=1,
            constraints={"min_spice": 4}
        )
        assert c1["items"][0]["dish_id"] == "D1815"
        assert c1["items"][0]["spice_level"] == 4

        # Swap to milder D1819 replacing min_spice with max_spice
        c2 = cart_svc.edit_cart(
            seeded_db, sess, mclock.as_clock(), user_id=uid, dish_id="D1819",
            replace_dish_id="D1815", quantity=1, action="swap",
            constraints={"max_spice": 1}
        )
        assert c2["items"][0]["dish_id"] == "D1819"
        assert c2["items"][0]["spice_level"] == 1
        assert c2["restaurant_id"] == "R073"


def test_exact_2000_one_approval_and_2001_two_approvals(
    seeded_db: Database, test_settings: Settings, mclock: MutableClock
) -> None:
    # Add two isolated synthetic fixture dishes to open R001 at ₹2000 and ₹2001
    with seeded_db.session() as sess:
        sess.add(Dish(id="DF2000", restaurant_id="R001", name="Fixture 2000", veg_type="veg",
                      jain_friendly=True, spice_level=2, allergens_json="[]", price=2000, prep_minutes=10, rating=4.5))
        sess.add(Dish(id="DF2001", restaurant_id="R001", name="Fixture 2001", veg_type="veg",
                      jain_friendly=True, spice_level=2, allergens_json="[]", price=2001, prep_minutes=10, rating=4.5))
        sess.commit()

    clk = mclock.as_clock()
    u1 = create_user_with_profile(seeded_db, mclock, user_id="u-2000", city="Bengaluru", diet="veg", budget=3000)
    with seeded_db.session() as sess:
        cart_svc.edit_cart(seeded_db, sess, clk, user_id=u1, dish_id="DF2000", quantity=1)
        p1 = checkout_svc.preview_order(seeded_db, sess, clk, test_settings, user_id=u1)
        assert p1["requires_second_confirmation"] is False
        o1 = checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u1, confirmation_id=p1["confirmation_id"])
        assert o1["status"] == "PLACED"
        assert o1["total"] == 2000

    u2 = create_user_with_profile(seeded_db, mclock, user_id="u-2001", city="Bengaluru", diet="veg", budget=3000)
    with seeded_db.session() as sess:
        cart_svc.edit_cart(seeded_db, sess, clk, user_id=u2, dish_id="DF2001", quantity=1)
        p2 = checkout_svc.preview_order(seeded_db, sess, clk, test_settings, user_id=u2)
        assert p2["requires_second_confirmation"] is True
        ch = checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u2, confirmation_id=p2["confirmation_id"])
        assert ch["status"] == "RECONFIRM_REQUIRED"
        assert ch["total"] == 2001
        o2 = checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u2, confirmation_id=ch["confirmation_id"])
        assert o2["status"] == "PLACED"
        assert o2["total"] == 2001


def test_real_catalogue_2176_two_stage_and_replay(
    seeded_db: Database, test_settings: Settings, mclock: MutableClock
) -> None:
    clk = mclock.as_clock()
    uid = create_user_with_profile(seeded_db, mclock, user_id="u-2176", city="Bengaluru", diet="veg", budget=3000)
    with seeded_db.session() as sess:
        c = cart_svc.edit_cart(seeded_db, sess, clk, user_id=uid, dish_id="D2114", quantity=8, action="set")
        assert c["total"] == 2176
        p = checkout_svc.preview_order(seeded_db, sess, clk, test_settings, user_id=uid)
        assert p["requires_second_confirmation"] is True
        cid1 = p["confirmation_id"]

        # First yes -> RECONFIRM_REQUIRED, zero orders
        r1 = checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=uid, confirmation_id=cid1)
        assert r1["status"] == "RECONFIRM_REQUIRED"
        cid2 = r1["confirmation_id"]
        assert cid2 != cid1

        # Replaying cid1 fails
        with pytest.raises(CommerceError) as exc_rep1:
            checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=uid, confirmation_id=cid1)
        assert exc_rep1.value.code == "ALREADY_USED"

        # Second yes -> PLACED
        r2 = checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=uid, confirmation_id=cid2)
        assert r2["status"] == "PLACED"
        assert r2["total"] == 2176

        # Replaying cid2 fails and returns owner's existing order_id
        with pytest.raises(CommerceError) as exc_rep2:
            checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=uid, confirmation_id=cid2)
        assert exc_rep2.value.code == "ALREADY_USED"
        assert exc_rep2.value.details["order_id"] == r2["order_id"]


def test_expired_forged_cross_user_and_stale_previews(
    seeded_db: Database, test_settings: Settings, mclock: MutableClock
) -> None:
    clk = mclock.as_clock()
    u_a = create_user_with_profile(seeded_db, mclock, user_id="u-a", city="Bengaluru", diet="veg", budget=1000)
    u_b = create_user_with_profile(seeded_db, mclock, user_id="u-b", city="Bengaluru", diet="veg", budget=1000)

    with seeded_db.session() as sess:
        cart_svc.edit_cart(seeded_db, sess, clk, user_id=u_a, dish_id="D2114", quantity=1)
        p = checkout_svc.preview_order(seeded_db, sess, clk, test_settings, user_id=u_a)
        cid = p["confirmation_id"]

        # Cross-user rejected
        with pytest.raises(CommerceError) as exc_x:
            checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u_b, confirmation_id=cid)
        assert exc_x.value.code == "INVALID_CONFIRMATION"

        # Forged rejected
        with pytest.raises(CommerceError) as exc_f:
            checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u_a, confirmation_id="forged_" + "x" * 32)
        assert exc_f.value.code == "INVALID_CONFIRMATION"

        # Expired rejected (advance past 5 min)
        mclock.advance(seconds=301)
        with pytest.raises(CommerceError) as exc_e:
            checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u_a, confirmation_id=cid)
        assert exc_e.value.code == "EXPIRED_PREVIEW"

        # Edited cart invalidates active preview
        p2 = checkout_svc.preview_order(seeded_db, sess, clk, test_settings, user_id=u_a)
        cart_svc.edit_cart(seeded_db, sess, clk, user_id=u_a, dish_id="D2114", quantity=2, action="set")
        with pytest.raises(CommerceError) as exc_s:
            checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=u_a, confirmation_id=p2["confirmation_id"])
        assert exc_s.value.code == "STALE_PREVIEW"


def test_concurrent_place_order_creates_exactly_one_order(
    seeded_db: Database, test_settings: Settings, mclock: MutableClock
) -> None:
    clk = mclock.as_clock()
    uid = create_user_with_profile(seeded_db, mclock, user_id="u-race", city="Bengaluru", diet="veg", budget=1000)
    with seeded_db.session() as sess:
        cart_svc.edit_cart(seeded_db, sess, clk, user_id=uid, dish_id="D2114", quantity=1)
        p = checkout_svc.preview_order(seeded_db, sess, clk, test_settings, user_id=uid)
        cid = p["confirmation_id"]

    results: list[str] = []
    lock = threading.Lock()
    barrier = threading.Barrier(4)

    def worker() -> None:
        barrier.wait()
        try:
            with seeded_db.session() as sess:
                out = checkout_svc.place_order(seeded_db, sess, clk, test_settings, user_id=uid, confirmation_id=cid)
                with lock:
                    results.append(out["status"])
        except CommerceError as exc:
            with lock:
                results.append(exc.code)

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert results.count("PLACED") == 1
    assert results.count("ALREADY_USED") == 3
