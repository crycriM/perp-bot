"""HL public default l2Book is throttled to ~18.3 s (20 levels); fast l2Book
("fast": true) is ~540 ms (5 levels); `bbo` is block cadence (~200 ms L1).
The book the strategy sees layers full depth, fast top-of-book, and bbo touch."""
import json

import pytest

from perp_bot.hl_lob import BookOverlay, load_lob_capture

DEPTH_BIDS = ((10.0, 5.0), (9.9, 3.0), (9.8, 2.0))
DEPTH_ASKS = ((10.1, 4.0), (10.2, 6.0), (10.3, 1.0))


def _overlay():
    overlay = BookOverlay()
    overlay.on_l2(1000, DEPTH_BIDS, DEPTH_ASKS)
    return overlay


def test_bbo_before_any_l2_has_no_depth_to_overlay():
    assert BookOverlay().on_bbo(1000, (10.0, 1.0), (10.1, 1.0)) is None


def test_bbo_drops_stale_better_levels_and_keeps_deeper_ones():
    bids, asks = _overlay().on_bbo(1200, (9.95, 2.0), (10.15, 3.0))
    assert bids == ((9.95, 2.0), (9.9, 3.0), (9.8, 2.0))
    assert asks == ((10.15, 3.0), (10.2, 6.0), (10.3, 1.0))


def test_bbo_inside_the_old_touch_is_added_on_top():
    bids, asks = _overlay().on_bbo(1200, (10.02, 7.0), (10.08, 1.0))
    assert bids[:2] == ((10.02, 7.0), (10.0, 5.0)) and asks[:2] == ((10.08, 1.0), (10.1, 4.0))


def test_bbo_same_price_replaces_size_and_touch_break_removes_levels_through_it():
    bids, asks = _overlay().on_bbo(1200, (10.0, 9.0), (10.1, 8.0))
    assert bids[0] == (10.0, 9.0) and asks[0] == (10.1, 8.0)
    bids, asks = _overlay().on_bbo(1200, (9.8, 1.0), (10.3, 1.0))
    assert bids == ((9.8, 1.0),) and asks == ((10.3, 1.0),)


def test_one_sided_or_crossed_bbo_is_not_applied():
    overlay = _overlay()
    assert overlay.on_bbo(1200, None, (10.1, 1.0)) is None
    with pytest.raises(ValueError):
        overlay.on_bbo(1300, (10.2, 1.0), (10.1, 1.0))


def test_l2_arriving_after_a_newer_bbo_keeps_the_bbo_touch():
    overlay = _overlay()
    overlay.on_bbo(2000, (9.95, 2.0), (10.15, 3.0))
    bids, asks = overlay.on_l2(1900, DEPTH_BIDS, DEPTH_ASKS)  # older than the bbo
    assert bids[0] == (9.95, 2.0) and asks[0] == (10.15, 3.0)
    bids, asks = overlay.on_l2(2100, DEPTH_BIDS, DEPTH_ASKS)  # newer: plain snapshot wins
    assert bids == DEPTH_BIDS and asks == DEPTH_ASKS


def test_healthy_while_l2_touch_matches_the_last_bbo_at_or_before_it():
    overlay = _overlay()
    for i in range(6):
        overlay.on_bbo(2000 + i * 5500, (10.0, 1.0), (10.1, 1.0))
        overlay.on_l2(2000 + i * 5500 + 100, DEPTH_BIDS, DEPTH_ASKS)
    assert overlay.healthy


def test_silent_bbo_stream_turns_unhealthy_after_three_disagreeing_l2_snapshots():
    overlay = BookOverlay()
    overlay.on_bbo(900, (10.0, 1.0), (10.1, 1.0))  # recorded even before depth exists
    overlay.on_l2(1000, DEPTH_BIDS, DEPTH_ASKS)
    moved = ((10.05, 5.0), (9.9, 3.0)), ((10.15, 4.0), (10.2, 6.0))  # market moved, no bbo arrived
    for i in range(2):
        overlay.on_l2(7000 + i * 5500, *moved)
        assert overlay.healthy
    overlay.on_l2(18000, *moved)
    assert not overlay.healthy
    overlay.on_bbo(18100, (10.05, 5.0), (10.15, 4.0))
    overlay.on_l2(23500, *moved)  # agreement resets the streak
    assert overlay.healthy


def test_startup_l2_before_any_bbo_and_no_bbo_at_all_are_distinguished():
    overlay = BookOverlay()
    overlay.on_l2(1000, DEPTH_BIDS, DEPTH_ASKS)
    assert overlay.healthy  # one l2 without a bbo is just startup
    overlay.on_l2(6500, DEPTH_BIDS, DEPTH_ASKS)
    overlay.on_l2(12000, DEPTH_BIDS, DEPTH_ASKS)
    assert not overlay.healthy  # bbo never delivered


def _l2(ts, bid, ask, coin="ENA"):
    return {"channel": "l2Book", "data": {"coin": coin, "time": ts, "levels": [
        [{"px": str(bid), "sz": "100", "n": 1}, {"px": str(bid - 0.01), "sz": "50", "n": 1}],
        [{"px": str(ask), "sz": "200", "n": 1}, {"px": str(ask + 0.01), "sz": "60", "n": 1}]]}}


def _bbo(ts, bid, ask, coin="ENA"):
    side = lambda px: None if px is None else {"px": str(px), "sz": "7", "n": 1}
    return {"channel": "bbo", "data": {"coin": coin, "time": ts, "bbo": [side(bid), side(ask)]}}


def test_loader_emits_a_book_per_bbo_on_top_of_the_latest_l2(tmp_path):
    path = tmp_path / "events.jsonl"
    events = [
        {"channel": "pong"}, {"channel": "subscriptionResponse", "data": {}},
        {"received_at_ms": 1050, **_l2(1000, 1.00, 1.02)},
        {"received_at_ms": 1300, **_bbo(1200, 1.01, 1.02)},
        {"received_at_ms": 1400, **_bbo(1350, None, 1.03)},          # one-sided: ignored
        {"received_at_ms": 1500, **_bbo(1400, 1.005, 1.03, "VVV")},  # other coin: ignored
        {"received_at_ms": 6600, **_l2(6500, 1.01, 1.03)},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))

    replay = load_lob_capture(path, "ENA")

    assert [b.ts for b in replay.books] == [1.05, 1.3, 6.6]
    assert [b.exchange_ts for b in replay.books] == [1.0, 1.2, 6.5]
    assert replay.books[1].bids == ((1.01, 7.0), (1.0, 100.0), (0.99, 50.0))
    assert replay.books[1].asks[0] == (1.02, 7.0)
    assert len(replay.snapshots) == 3 and replay.snapshots[1].mid == pytest.approx(1.015)


FULL_BIDS = (
    (10.0, 5.0), (9.9, 4.0), (9.8, 3.0), (9.7, 2.0),
    (9.6, 1.5), (9.5, 1.0), (9.4, 0.5),
)
FULL_ASKS = (
    (10.1, 5.0), (10.2, 4.0), (10.3, 3.0), (10.4, 2.0),
    (10.5, 1.5), (10.6, 1.0), (10.7, 0.5),
)
FAST_BIDS = ((10.05, 9.0), (9.95, 8.0), (9.85, 7.0), (9.75, 6.0), (9.65, 5.0))
FAST_ASKS = ((10.15, 9.0), (10.25, 8.0), (10.35, 7.0), (10.45, 6.0), (10.55, 5.0))


def test_on_l2_fast_merges_deeper_full_levels_when_newer():
    overlay = BookOverlay()
    overlay.on_l2(1000, FULL_BIDS, FULL_ASKS)
    bids, asks = overlay.on_l2_fast(1540, FAST_BIDS, FAST_ASKS)
    assert bids == FAST_BIDS + ((9.6, 1.5), (9.5, 1.0), (9.4, 0.5))
    assert asks == FAST_ASKS + ((10.6, 1.0), (10.7, 0.5))


def test_on_l2_fast_works_without_full_and_allows_bbo_immediately():
    overlay = BookOverlay()
    bids, asks = overlay.on_l2_fast(540, FAST_BIDS, FAST_ASKS)
    assert bids == FAST_BIDS and asks == FAST_ASKS
    bids, asks = overlay.on_bbo(740, (10.06, 2.0), (10.14, 3.0))
    assert bids == ((10.06, 2.0),) + FAST_BIDS
    assert asks == ((10.14, 3.0),) + FAST_ASKS


def test_full_l2_newer_or_equal_replaces_fast_depth():
    overlay = BookOverlay()
    overlay.on_l2_fast(1000, FAST_BIDS, FAST_ASKS)
    # Equal timestamp: full wins
    bids, asks = overlay.on_l2(1000, FULL_BIDS, FULL_ASKS)
    assert bids == FULL_BIDS and asks == FULL_ASKS
    # Newer full also wins
    overlay.on_l2_fast(1500, FAST_BIDS, FAST_ASKS)
    bids, asks = overlay.on_l2(2000, FULL_BIDS, FULL_ASKS)
    assert bids == FULL_BIDS and asks == FULL_ASKS


def test_bbo_only_overlays_when_strictly_newer_than_newest_depth_layer():
    overlay = BookOverlay()
    overlay.on_l2(1000, FULL_BIDS, FULL_ASKS)
    overlay.on_bbo(1200, (10.02, 1.0), (10.08, 1.0))
    # Fast arriving strictly after bbo wins (no stale bbo overlay)
    bids, asks = overlay.on_l2_fast(1540, FAST_BIDS, FAST_ASKS)
    assert bids[:5] == FAST_BIDS and asks[:5] == FAST_ASKS
    # Late bbo at/before fast timestamp does not revert the touch
    bids, asks = overlay.on_bbo(1540, (10.01, 2.0), (10.09, 2.0))
    assert bids[:5] == FAST_BIDS and asks[:5] == FAST_ASKS
    # Strictly newer bbo overlays on top of merged fast + full tail
    bids, asks = overlay.on_bbo(1740, (10.07, 3.0), (10.13, 4.0))
    assert bids == ((10.07, 3.0),) + FAST_BIDS + ((9.6, 1.5), (9.5, 1.0), (9.4, 0.5))
    assert asks == ((10.13, 4.0),) + FAST_ASKS + ((10.6, 1.0), (10.7, 0.5))


def test_silent_bbo_detected_in_three_fast_snapshots():
    overlay = BookOverlay()
    overlay.on_bbo(500, (10.0, 1.0), (10.1, 1.0))
    overlay.on_l2(500, FULL_BIDS, FULL_ASKS)
    assert overlay.healthy
    # Market moves and bbo goes silent; 3 fast snapshots (~1.6 s) trigger unhealthy
    for i in range(2):
        overlay.on_l2(1040 + i * 540, FAST_BIDS, FAST_ASKS, fast=True)
        assert overlay.healthy
    overlay.on_l2_fast(2120, FAST_BIDS, FAST_ASKS)
    assert not overlay.healthy


def _l2_levels(ts, bids, asks, coin="ENA", *, fast=None):
    rec = {
        "channel": "l2Book",
        "data": {
            "coin": coin,
            "time": ts,
            "levels": [
                [{"px": str(p), "sz": str(s), "n": 1} for p, s in bids],
                [{"px": str(p), "sz": str(s), "n": 1} for p, s in asks],
            ],
        },
    }
    if fast is not None:
        rec["fast"] = fast
    return rec


def test_loader_routes_explicit_fast_flag_for_3_tier_merge(tmp_path):
    path = tmp_path / "events.jsonl"
    events = [
        {"received_at_ms": 1000, **_l2_levels(1000, FULL_BIDS, FULL_ASKS, fast=False)},
        {"received_at_ms": 1540, **_l2_levels(1540, FAST_BIDS, FAST_ASKS, fast=True)},
        {"received_at_ms": 1740, **_bbo(1740, 10.07, 10.13)},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))

    replay = load_lob_capture(path, "ENA")
    assert len(replay.books) == 3
    assert replay.books[1].bids == FAST_BIDS + ((9.6, 1.5), (9.5, 1.0), (9.4, 0.5))
    assert replay.books[1].asks == FAST_ASKS + ((10.6, 1.0), (10.7, 0.5))
    assert replay.books[2].bids[0] == (10.07, 7.0)
    assert replay.books[2].bids[-1] == (9.4, 0.5)
    assert replay.books[2].asks[0] == (10.13, 7.0)
    assert replay.books[2].asks[-1] == (10.7, 0.5)


def test_loader_routes_untagged_dual_subscription_by_depth_full_first(tmp_path):
    path = tmp_path / "events.jsonl"
    events = [
        {"received_at_ms": 1000, **_l2_levels(1000, FULL_BIDS, FULL_ASKS)},
        {"received_at_ms": 1540, **_l2_levels(1540, FAST_BIDS, FAST_ASKS)},
        {"received_at_ms": 1740, **_bbo(1740, 10.07, 10.13)},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))

    replay = load_lob_capture(path, "ENA")
    assert replay.books[1].bids == FAST_BIDS + ((9.6, 1.5), (9.5, 1.0), (9.4, 0.5))
    assert replay.books[1].asks == FAST_ASKS + ((10.6, 1.0), (10.7, 0.5))
    assert replay.books[2].bids[0] == (10.07, 7.0)
    assert replay.books[2].bids[-1] == (9.4, 0.5)


def test_loader_routes_untagged_dual_subscription_fast_first_then_older_full(tmp_path):
    path = tmp_path / "events.jsonl"
    events = [
        {"received_at_ms": 1540, **_l2_levels(1540, FAST_BIDS, FAST_ASKS)},
        {"received_at_ms": 1600, **_l2_levels(1000, FULL_BIDS, FULL_ASKS)},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))

    replay = load_lob_capture(path, "ENA")
    assert replay.books[0].bids == FAST_BIDS
    assert replay.books[1].bids == FAST_BIDS + ((9.6, 1.5), (9.5, 1.0), (9.4, 0.5))
    assert replay.books[1].asks == FAST_ASKS + ((10.6, 1.0), (10.7, 0.5))


def test_loader_fast_only_untagged_capture_keeps_no_stale_deeper_levels(tmp_path):
    path = tmp_path / "events.jsonl"
    moved_bids = ((10.5, 1.0), (10.4, 1.0), (10.3, 1.0), (10.2, 1.0), (10.1, 1.0))
    moved_asks = ((10.6, 1.0), (10.7, 1.0), (10.8, 1.0), (10.9, 1.0), (11.0, 1.0))
    events = [
        {"received_at_ms": 540, **_l2_levels(540, FAST_BIDS, FAST_ASKS)},
        {"received_at_ms": 1080, **_l2_levels(1080, moved_bids, moved_asks)},
    ]
    path.write_text("".join(json.dumps(e) + "\n" for e in events))

    replay = load_lob_capture(path, "ENA")
    assert replay.books[1].bids == moved_bids
    assert replay.books[1].asks == moved_asks
