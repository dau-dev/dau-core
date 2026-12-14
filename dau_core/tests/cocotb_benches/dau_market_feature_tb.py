from __future__ import annotations

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.temporal import MarketFeatures, SignRule, market_features

SIGN_RULE = SignRule(int(os.environ.get("DAU_MARKET_FEATURE_SIGN_RULE", "0")))
OUTPUT_WORDS = int(os.environ.get("DAU_MARKET_FEATURE_OUTPUT_WORDS", "7"))

# (symbol, time, price, size, bid, ask)
_ROWS = [
    (570, 100, 12, 5, 10, 12),  # price at ask -> above mid -> +1
    (570, 101, 9, 3, 8, 12),  # below mid (10) -> -1
    (570, 102, 11, 7, 10, 12),  # at mid (11) -> 0 (Lee-Ready: tick, an uptick -> +1)
    (571, 100, 50, 4, 48, 52),  # mid 50, price 50 -> 0 (Lee-Ready: first of its symbol -> 0)
    (571, 110, 55, 9, 50, 54),  # mid 52, price 55 -> +1
    (572, 5, -3, 2, -6, -2),  # negative prices; mid (-6-2)//2 = -4; price -3 > -4 -> +1
]

# every row at its exact midpoint unless noted, so Lee-Ready falls to the tick test
_TICK_ROWS = [
    (7, 1, 10, 1, 9, 11),  # first of symbol 7 -> 0
    (7, 2, 10, 1, 9, 11),  # no change yet -> 0
    (7, 3, 12, 1, 11, 13),  # uptick -> +1
    (7, 4, 12, 1, 11, 13),  # zero tick holds -> +1
    (7, 5, 11, 1, 10, 12),  # downtick -> -1
    (7, 6, 13, 1, 10, 12),  # above the quote -> +1 (and an uptick)
    (7, 7, 13, 1, 12, 14),  # zero tick holds the uptick -> +1
    (8, 1, 13, 1, 12, 14),  # symbol change resets, same price -> 0
    (8, 2, 5, 1, 4, 6),  # downtick -> -1
    (8, 3, 10, 1, 10, 11),  # odd quote sum: 20 < 21 -> -1; the floored midpoint (10) calls it 0
]
_TICK_SIGNS = [0, 0, 1, 1, -1, 1, 1, 0, -1, -1]


def _golden(rows):
    return market_features(rows, sign_rule=SIGN_RULE, spread_products=OUTPUT_WORDS == 9)


@cocotb.test()
async def feature_core_matches_golden(dut):
    await _start(dut)
    feats = await _run(dut, _ROWS)
    assert feats == _golden(_ROWS)


@cocotb.test()
async def feature_core_backpressure_both_sides(dut):
    await _start(dut)
    feats = await _run(dut, _ROWS, ready_pattern=(1, 0, 0, 1), valid_pattern=(1, 1, 0, 1, 0))
    assert feats == _golden(_ROWS)


@cocotb.test()
async def feature_core_int64_dollar_volume(dut):
    await _start(dut)
    rows = [(3, 1, 2**30, 5000, 2**30 - 10, 2**30 + 10)]
    feats = await _run(dut, rows)
    assert feats == _golden(rows)
    assert feats[0].dollar_volume == 2**30 * 5000


@cocotb.test()
async def feature_core_wide_spread_and_midpoint_do_not_overflow(dut):
    await _start(dut)
    # opposite-sign quotes: spread = ask-bid = 2**32-1 exceeds int32; midpoint
    # sum also exceeds int32 — both must be exact vs the arbitrary-precision golden
    rows = [(4, 7, 0, 1, -(2**31), 2**31 - 1)]
    feats = await _run(dut, rows)
    assert feats == _golden(rows)
    assert feats[0].spread == 2**32 - 1
    assert feats[0].midpoint == -1  # (-2**31 + 2**31-1)//2 = -1//2 = -1


@cocotb.test()
async def feature_core_extreme_products(dut):
    await _start(dut)
    # 2*price - bid - ask at the 34-bit extremes, and a sign * size of 2**31
    rows = [
        (5, 1, 2**31 - 1, 2**29, -(2**31), -(2**31)),
        (5, 2, -(2**31), 2**29, 2**31 - 1, 2**31 - 1),
        (5, 3, 1, -(2**31), 0, 4),
    ]
    feats = await _run(dut, rows)
    assert feats == _golden(rows)
    assert feats[2].signed_volume == 2**31


@cocotb.test()
async def feature_core_single_row(dut):
    await _start(dut)
    rows = [(9, 42, 7, 3, 4, 8)]
    assert await _run(dut, rows) == _golden(rows)


@cocotb.test()
async def feature_core_ties_fall_to_the_tick_test(dut):
    await _start(dut)
    feats = await _run(dut, _TICK_ROWS)
    assert feats == _golden(_TICK_ROWS)
    if SIGN_RULE == SignRule.LEE_READY:
        assert [f.trade_sign for f in feats] == _TICK_SIGNS
    else:
        assert feats[-1].trade_sign == 0  # the floored midpoint calls the odd-sum row a tie


@cocotb.test()
async def feature_core_random_streams(dut):
    await _start(dut)
    rng = random.Random(11)
    for _ in range(3):
        rows = _random_stream(rng, symbols=5, rows_per_symbol=24)
        feats = await _run(dut, rows, ready_pattern=(1, 1, 0), valid_pattern=(1, 1, 1, 0))
        assert feats == _golden(rows)


@cocotb.test()
async def feature_core_tick_state_resets_between_batches(dut):
    await _start(dut)
    first = [(5, 1, 10, 1, 9, 11), (5, 2, 12, 1, 11, 13)]  # ends on an uptick
    second = [(5, 3, 12, 1, 11, 13)]  # same symbol, a tie: a fresh batch starts at 0
    assert await _run(dut, first) == _golden(first)
    assert await _run(dut, second) == _golden(second)
    assert (await _run(dut, first + second)) == _golden(first + second)


@cocotb.test()
async def feature_core_sustains_one_row_per_record(dut):
    await _start(dut)
    rows = _random_stream(random.Random(3), symbols=4, rows_per_symbol=16)
    send = cocotb.start_soon(_send_rows(dut, rows))
    words, cycles = await _collect_output(dut, (1,), with_cycles=True)
    await send
    await _accept_success_status(dut)
    assert len(words) == len(rows) * OUTPUT_WORDS
    # the output never idles once the first word is out: one row per OUTPUT_WORDS cycles
    assert cycles[-1] - cycles[0] + 1 == len(rows) * OUTPUT_WORDS


@cocotb.test()
async def feature_core_truncated_row_reports_stream_error(dut):
    await _start(dut)
    dut.output_ready.value = 1
    dut.input_data.value = 100  # r0 (time) with last asserted: a torn row
    dut.input_last.value = 1
    dut.input_valid.value = 1
    while True:
        await ReadOnly()
        fired = int(dut.input_ready.value) == 1
        await RisingEdge(dut.clk)
        if fired:
            break
    dut.input_valid.value = 0
    dut.input_last.value = 0
    await _expect_error(dut)


@cocotb.test()
async def feature_core_torn_row_after_rows_emits_them_first(dut):
    await _start(dut)
    rows = _ROWS[:2]
    words = _encode(rows) + [100]  # two whole rows, then r0 carrying last: a torn row
    send = cocotb.start_soon(_send_words(dut, words))
    out = []
    dut.output_ready.value = 1
    dut.status_ready.value = 1
    for _ in range(256):
        await ReadOnly()
        if int(dut.output_valid.value) == 1:
            assert int(dut.output_last.value) == 0
            out.append(int(dut.output_data.value))
        if int(dut.status_valid.value) == 1:
            assert int(dut.status_error.value) == 1
            assert int(dut.status_error_code.value) == 2
            break
        await RisingEdge(dut.clk)
    else:
        raise AssertionError("timed out waiting for error status")
    await RisingEdge(dut.clk)
    dut.status_ready.value = 0
    await send
    assert _decode_all(out) == _golden(rows)


def _random_stream(rng, *, symbols, rows_per_symbol):
    rows = []
    for symbol in rng.sample(range(1, 1000), symbols):
        price = rng.randrange(1000, 2000)
        for time in range(rows_per_symbol):
            price += rng.choice((0, 0, 1, -1, 3, -2))  # repeats keep the tick test holding
            bid = price - rng.randrange(0, 4)
            ask = bid + rng.randrange(0, 5)
            if rng.random() < 0.4:  # land on the quote's midpoint (or its floor on an odd sum)
                price = (bid + ask) // 2
            rows.append((symbol, time, price, rng.randrange(1, 1 << 20), bid, ask))
    return rows


async def _start(dut) -> None:
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start(start_high=False))
    dut.rst.value = 1
    dut.input_valid.value = 0
    dut.input_data.value = 0
    dut.input_last.value = 0
    dut.output_ready.value = 0
    dut.status_ready.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _run(dut, rows, *, ready_pattern=(1,), valid_pattern=(1,)):
    send = cocotb.start_soon(_send_rows(dut, rows, valid_pattern))
    words = await _collect_output(dut, ready_pattern)
    await send
    count = await _accept_success_status(dut)
    assert count == len(words) // OUTPUT_WORDS
    return _decode_all(words)


def _decode_all(words) -> list[MarketFeatures]:
    assert len(words) % OUTPUT_WORDS == 0, f"feature records are {OUTPUT_WORDS} words"
    return [_decode(words[offset : offset + OUTPUT_WORDS]) for offset in range(0, len(words), OUTPUT_WORDS)]


def _decode(words) -> MarketFeatures:
    return MarketFeatures(
        symbol_id=_s32(words[1] & 0xFFFFFFFF),
        time=_s64(words[0]),
        price=_s32(words[1] >> 32),
        size=_s32(words[3] & 0xFFFFFFFF),
        midpoint=_s32(words[2] & 0xFFFFFFFF),
        spread=_s64(words[4]),
        trade_sign=_s32(words[2] >> 32),
        signed_volume=_s64(words[5]),
        dollar_volume=_s64(words[6]),
        effective_spread=_s64(words[7]) if OUTPUT_WORDS == 9 else None,
        quoted_spread=_s64(words[8]) if OUTPUT_WORDS == 9 else None,
    )


def _encode(rows) -> list[int]:
    words = []
    for symbol, time, price, size, bid, ask in rows:
        words.append(time & ((1 << 64) - 1))
        words.append(((price & 0xFFFFFFFF) << 32) | (symbol & 0xFFFFFFFF))
        words.append(((ask & 0xFFFFFFFF) << 32) | (bid & 0xFFFFFFFF))
        words.append(size & 0xFFFFFFFF)
    return words


async def _send_rows(dut, rows, valid_pattern=(1,)) -> None:
    await _send_words(dut, _encode(rows), valid_pattern)


async def _send_words(dut, words, valid_pattern=(1,)) -> None:
    # input_last rides the final word
    cycle = 0
    for index, word in enumerate(words):
        while not valid_pattern[cycle % len(valid_pattern)]:
            dut.input_valid.value = 0
            cycle += 1
            await RisingEdge(dut.clk)
        dut.input_data.value = word
        dut.input_last.value = int(index == len(words) - 1)
        dut.input_valid.value = 1
        while True:
            await ReadOnly()
            fired = int(dut.input_ready.value) == 1
            await RisingEdge(dut.clk)
            cycle += 1
            if fired:
                break
    dut.input_valid.value = 0
    dut.input_last.value = 0


async def _collect_output(dut, ready_pattern, *, with_cycles=False):
    words = []
    cycles = []
    for pattern_index in range(8192):
        ready = ready_pattern[pattern_index % len(ready_pattern)]
        dut.output_ready.value = ready
        await ReadOnly()
        fired = ready == 1 and int(dut.output_valid.value) == 1
        word = int(dut.output_data.value)
        last = int(dut.output_last.value)
        await RisingEdge(dut.clk)
        if fired:
            words.append(word)
            cycles.append(pattern_index)
            if last == 1:
                dut.output_ready.value = 0
                return (words, cycles) if with_cycles else words
    raise AssertionError("timed out collecting feature output")


async def _accept_success_status(dut) -> int:
    dut.status_ready.value = 1
    for _ in range(128):
        if int(dut.status_valid.value) == 1:
            assert int(dut.status_error.value) == 0
            count = int(dut.feature_count.value)
            await RisingEdge(dut.clk)
            dut.status_ready.value = 0
            return count
        await RisingEdge(dut.clk)
    raise AssertionError("timed out waiting for success status")


async def _expect_error(dut) -> None:
    dut.status_ready.value = 1
    for _ in range(64):
        if int(dut.status_valid.value) == 1:
            assert int(dut.status_error.value) == 1
            assert int(dut.status_error_code.value) == 2
            await RisingEdge(dut.clk)
            dut.status_ready.value = 0
            return
        await RisingEdge(dut.clk)
    raise AssertionError("timed out waiting for error status")


def _s32(value: int) -> int:
    return value - (1 << 32) if value >= 1 << 31 else value


def _s64(value: int) -> int:
    return value - (1 << 64) if value >= 1 << 63 else value
