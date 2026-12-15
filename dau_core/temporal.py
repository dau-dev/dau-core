"""The golden of the market-feature core.

A per-row map from an aligned market row (a trade with the quote the as-of
join matched to it) to its derived features: midpoint, spread, trade sign,
signed volume and dollar volume, and optionally the effective and quoted
spread numerators. Everything is integer arithmetic in the encoded domain the
hardware sees: symbol ids are int32 dictionary codes, timestamps int64,
prices and sizes int64 fixed point.

The time-series goldens (as-of join, bars, rolling windows, grid variance)
live in ``dau_timeseries.temporal``, beside the cores that compute them.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import IntEnum

# An aligned market row in the encoded domain: a trade and its quote.
MarketRow = tuple[int, int, int, int, int, int]  # (symbol_id, time, price, size, bid, ask)


def midpoint(bid: int, ask: int) -> int:
    """``(bid + ask) // 2`` (floor). The quote midpoint in the price scale."""
    return (bid + ask) // 2


def spread(bid: int, ask: int) -> int:
    """``ask - bid`` in the price scale."""
    return ask - bid


def trade_sign(price: int, bid: int, ask: int) -> int:
    """The stateless quote-rule trade sign: ``+1`` above the midpoint, ``-1``
    below, ``0`` at it. The midpoint is floored; :func:`midrange_sign` is the
    exact comparison."""
    mid = midpoint(bid, ask)
    if price > mid:
        return 1
    if price < mid:
        return -1
    return 0


def midrange_sign(value: int, low: int, high: int) -> int:
    """The sign of ``2*value - (low + high)``: where ``value`` sits against the
    exact midpoint of ``[low, high]``, no rounding. The quote rule of the
    Lee-Ready trade sign (value = price, low/high = bid/ask)."""
    twice, total = 2 * value, low + high
    return (twice > total) - (twice < total)


def last_change_signs(keyed_values: Iterable[tuple[int, int]]) -> list[int]:
    """Per ``(key, value)`` row of a key-grouped stream, the sign of the last
    nonzero change of ``value`` within its key, in stream order; rows of a key
    before its first change get 0. State resets when the key changes. This is
    the tick test (key = symbol, value = trade price)."""
    out: list[int] = []
    last_key: int | None = None
    last_value = last_sign = 0
    for key, value in keyed_values:
        if key != last_key:
            last_key, last_sign = key, 0
        elif value != last_value:
            last_sign = 1 if value > last_value else -1
        last_value = value
        out.append(last_sign)
    return out


class SignRule(IntEnum):
    """How :func:`market_features` signs a trade (the core's ``SIGN_RULE``)."""

    # quote rule against the floored midpoint, 0 at it (:func:`trade_sign`)
    QUOTE_FLOOR = 0
    # Lee-Ready: the exact quote rule (:func:`midrange_sign`), the tick test
    # (:func:`last_change_signs`) on a tie
    LEE_READY = 1


def row_signs(rows: Iterable[MarketRow], sign_rule: SignRule = SignRule.QUOTE_FLOOR) -> list[int]:
    """The trade sign of each aligned market row under ``sign_rule``. Lee-Ready
    is stateful: the rows must be symbol-grouped and time-ordered."""
    rows = list(rows)
    if sign_rule == SignRule.QUOTE_FLOOR:
        return [trade_sign(price, bid, ask) for _, _, price, _, bid, ask in rows]
    ticks = last_change_signs((symbol_id, price) for symbol_id, _, price, _, _, _ in rows)
    return [midrange_sign(price, bid, ask) or tick for (_, _, price, _, bid, ask), tick in zip(rows, ticks, strict=True)]


def effective_spread_numerator(side: int, price: int, size: int, bid: int, ask: int) -> int:
    """``side * (2*price - bid - ask) * size``: twice the signed distance from
    the exact midpoint, size-weighted. Summed and divided by summed size, the
    effective spread."""
    return side * (2 * price - bid - ask) * size


def quoted_spread_numerator(size: int, bid: int, ask: int) -> int:
    """``(ask - bid) * size``: the size-weighted quoted spread numerator."""
    return (ask - bid) * size


def dollar_volume(price: int, size: int) -> int:
    """``price * size`` — notional in ``price_scale * size_scale`` units (the
    VWAP numerator; exact, host rescales)."""
    return price * size


@dataclass(frozen=True)
class MarketFeatures:
    """The per-row derived features of one aligned market row."""

    symbol_id: int
    time: int
    price: int
    size: int
    midpoint: int
    spread: int
    trade_sign: int
    signed_volume: int
    dollar_volume: int
    # set only when the spread products are asked for
    effective_spread: int | None = None
    quoted_spread: int | None = None


def market_features(rows: Iterable[MarketRow], *, sign_rule: SignRule = SignRule.QUOTE_FLOOR, spread_products: bool = False) -> list[MarketFeatures]:
    """Derive the fused per-row market features for a stream of aligned market
    rows (the ``derive`` stage of the workflow plan). ``sign_rule`` picks the
    trade sign (signed volume follows it); ``spread_products`` adds the
    effective and quoted spread numerators, signed by the same sign."""
    rows = list(rows)
    out: list[MarketFeatures] = []
    for (symbol_id, time, price, size, bid, ask), side in zip(rows, row_signs(rows, sign_rule), strict=True):
        out.append(
            MarketFeatures(
                symbol_id=symbol_id,
                time=time,
                price=price,
                size=size,
                midpoint=midpoint(bid, ask),
                spread=spread(bid, ask),
                trade_sign=side,
                signed_volume=side * size,
                dollar_volume=dollar_volume(price, size),
                effective_spread=effective_spread_numerator(side, price, size, bid, ask) if spread_products else None,
                quoted_spread=quoted_spread_numerator(size, bid, ask) if spread_products else None,
            )
        )
    return out
