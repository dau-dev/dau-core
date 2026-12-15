from __future__ import annotations

from dau_core.temporal import (
    SignRule,
    dollar_volume,
    last_change_signs,
    market_features,
    midpoint,
    midrange_sign,
    row_signs,
    spread,
    trade_sign,
)


def test_market_feature_primitives() -> None:
    assert midpoint(100, 104) == 102
    assert midpoint(100, 105) == 102  # floor
    assert spread(100, 104) == 4
    assert trade_sign(103, 100, 104) == 1
    assert trade_sign(101, 100, 104) == -1
    assert trade_sign(102, 100, 104) == 0
    assert dollar_volume(103, 5) == 515


def test_market_features_derives_every_field() -> None:
    rows = [(0, 10, 103, 5, 100, 104)]
    (f,) = market_features(rows)
    assert (f.midpoint, f.spread, f.trade_sign, f.signed_volume, f.dollar_volume) == (102, 4, 1, 5, 515)
    assert (f.effective_spread, f.quoted_spread) == (None, None)


def test_midrange_sign_compares_against_the_exact_midpoint() -> None:
    assert midrange_sign(11, 10, 12) == 0
    assert midrange_sign(10, 10, 11) == -1  # 20 < 21; the floored midpoint (10) calls it a tie
    assert trade_sign(10, 10, 11) == 0
    assert midrange_sign(11, 10, 11) == 1
    assert midrange_sign(-3, -6, -2) == 1


def test_last_change_signs_is_the_tick_test() -> None:
    keyed = [(7, 10), (7, 10), (7, 12), (7, 12), (7, 11), (8, 11), (8, 11), (8, 13)]
    # 0 before a symbol's first change; a zero tick holds; a symbol change resets
    assert last_change_signs(keyed) == [0, 0, 1, 1, -1, 0, 0, 1]


def test_lee_ready_takes_the_quote_rule_and_falls_back_to_the_tick_test() -> None:
    rows = [
        (7, 1, 10, 1, 9, 11),  # tie, first of symbol -> 0
        (7, 2, 12, 1, 11, 13),  # tie, uptick -> +1
        (7, 3, 12, 1, 12, 14),  # below the quote -> -1, tick state still +1
        (7, 4, 12, 1, 11, 13),  # tie, zero tick holds -> +1
        (8, 1, 12, 1, 11, 13),  # tie, new symbol -> 0
    ]
    assert row_signs(rows, SignRule.LEE_READY) == [0, 1, -1, 1, 0]
    assert row_signs(rows) == [0, 0, -1, 0, 0]


def test_market_features_spread_products_follow_the_sign() -> None:
    rows = [(0, 10, 103, 5, 100, 104), (0, 11, 102, 4, 100, 104), (0, 12, 101, 3, 100, 103)]
    feats = market_features(rows, sign_rule=SignRule.LEE_READY, spread_products=True)
    # 2p - b - a = 2, 0 (tick test: downtick -> -1), -1 (exact quote rule; floored midpoint 101 is a tie)
    assert [f.trade_sign for f in feats] == [1, -1, -1]
    assert [f.signed_volume for f in feats] == [5, -4, -3]
    assert [f.effective_spread for f in feats] == [10, 0, 3]
    assert [f.quoted_spread for f in feats] == [20, 16, 9]
    assert market_features(rows, spread_products=True)[2].trade_sign == 0
