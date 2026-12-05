"""Wide-lane streaming top-k: SLOTS whole quad rows per beat, golden-equal
to ``streaming_top_k`` over the rows in beat order. The all-ones PAD row is
never ranked, and the drained record is the 64-bit core's, word for word.
The collect/status harness is shared with the 64-bit bench."""

from __future__ import annotations

import os
import random

import cocotb

from dau_core.operators import streaming_top_k
from dau_core.tests.cocotb_benches.dau_streaming_top_k_tb import _accept_success_status, _collect_output, _decode_row, _start
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _PAD_ROW, _beats, _send_beats, _slots
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest

K = int(os.environ.get("DAU_TOP_K", "8"))
_INT32_MIN, _INT32_MAX = -(1 << 31), (1 << 31) - 1


async def _run(dut, rows, *, ready_pattern=(1,), beats=None):
    send = cocotb.start_soon(_send_beats(dut, beats if beats is not None else _beats(rows, _slots(dut))))
    words = await _collect_output(dut, ready_pattern)
    await send
    count = await _accept_success_status(dut)
    assert len(words) % 2 == 0, "top-k rows are two words"
    assert count == len(words) // 2
    return [_decode_row(words[offset], words[offset + 1]) for offset in range(0, len(words), 2)]


def _random_rows(rng: random.Random, count: int, *, low: int = -40, high: int = 40):
    # the arrival index rides the payload, so a row kept out of order is caught
    return [(rng.randint(low, high), index, rng.randint(0, 50), rng.randint(0, 50)) for index in range(count)]


@cocotb.test()
async def sustained_ingest_meets_registry_floor(dut):
    """Keys that never rise: once the array is full no row is a candidate,
    which is the regime the declared rate describes. The K rows that fill
    the array each take a cycle, so the stream is long enough to spread
    them under the probe's tolerance."""
    await _start(dut)
    slots = _slots(dut)
    rows = [(-index, index, 0, 0) for index in range(max(512, 256 * K) * slots)]
    beats = _beats(rows, slots)
    await assert_sustained_ingest(
        dut,
        "wide-streaming-top-k",
        send=lambda: _send_beats(dut, beats),
        input_beats=len(beats),
        rows_per_beat=slots,
        params={"SLOTS": slots, "K": K},
    )


@cocotb.test()
async def wide_top_k_matches_the_64_bit_golden(dut):
    await _start(dut)
    rng = random.Random(K * 11 + _slots(dut))
    for count in (1, K, K + 1, 5 * _slots(dut) + 1, 97):
        rows_in = _random_rows(rng, count)
        rows = await _run(dut, rows_in)
        assert rows == streaming_top_k(rows_in, k=K), (K, count, rows_in)


@cocotb.test()
async def ties_keep_the_earliest_arrival_across_slots_and_beats(dut):
    await _start(dut)
    tied = [(5, index, 0, 0) for index in range(K + 2 * _slots(dut) + 3)]
    rows = await _run(dut, tied)
    assert rows == [(5, index, 0, 0) for index in range(K)]


@cocotb.test()
async def rising_keys_make_every_row_a_candidate(dut):
    """The slowest input: each row beats the smallest key held, so every
    slot of every beat waits its turn for the array."""
    await _start(dut)
    rising = [(index, index, 0, 0) for index in range(6 * _slots(dut) + K)]
    rows = await _run(dut, rising)
    assert rows == streaming_top_k(rising, k=K)
    assert rows[0][0] == len(rising) - 1


@cocotb.test()
async def signed_keys_order_as_integers(dut):
    await _start(dut)
    rows_in = [(-1, 0, 0, 0), (1, 1, 0, 0), (_INT32_MIN, 2, 0, 0), (_INT32_MAX, 3, 0, 0), (0, 4, 0, 0)]
    rows = await _run(dut, rows_in)
    assert rows == streaming_top_k(rows_in, k=K)


@cocotb.test()
async def pad_rows_are_never_ranked(dut):
    """One real row in a beat of pads, and a real row whose fields are all
    -1 but for one: only the full all-ones row is the pad."""
    await _start(dut)
    rows = await _run(dut, [(3, 7, 8, 9)])
    assert rows == [(3, 7, 8, 9)]
    rows_in = [(-1, -1, -1, 2), (-5, 4, 5, 6)]
    rows = await _run(dut, rows_in)
    assert rows == streaming_top_k(rows_in, k=K)


@cocotb.test()
async def a_batch_of_pads_drains_no_rows(dut):
    await _start(dut)
    slots = _slots(dut)
    all_pad = 0
    for slot in range(slots):
        all_pad |= _PAD_ROW << (128 * slot)
    assert await _run(dut, [], beats=[all_pad, all_pad]) == []
    # and the next batch starts from an empty array
    rows = await _run(dut, [(1, 0, 0, 0), (2, 1, 0, 0)])
    assert rows == streaming_top_k([(1, 0, 0, 0), (2, 1, 0, 0)], k=K)


@cocotb.test()
async def a_trailing_all_pad_beat_closes_the_batch(dut):
    await _start(dut)
    slots = _slots(dut)
    rows_in = [(index % 7, index, 0, 0) for index in range(3 * slots)]
    beats = _beats(rows_in, slots)
    all_pad = 0
    for slot in range(slots):
        all_pad |= _PAD_ROW << (128 * slot)
    rows = await _run(dut, rows_in, beats=[*beats, all_pad])
    assert rows == streaming_top_k(rows_in, k=K)


@cocotb.test()
async def backpressured_drain_is_stable(dut):
    await _start(dut)
    rng = random.Random(K * 13 + 5)
    rows_in = _random_rows(rng, 9 * _slots(dut) + 2)
    rows = await _run(dut, rows_in, ready_pattern=(1, 0, 0, 1, 0))
    assert rows == streaming_top_k(rows_in, k=K)


@cocotb.test()
async def back_to_back_batches_start_from_an_empty_array(dut):
    await _start(dut)
    rng = random.Random(K * 17 + 3)
    first = _random_rows(rng, 4 * _slots(dut) + K, low=100, high=200)
    second = _random_rows(rng, 2 * _slots(dut) + 1, low=-200, high=-100)
    assert await _run(dut, first) == streaming_top_k(first, k=K)
    # every key of the second batch is below every key of the first
    assert await _run(dut, second) == streaming_top_k(second, k=K)


@cocotb.test()
async def long_random_streams_match_the_golden(dut):
    await _start(dut)
    rng = random.Random(K * 19 + _slots(dut))
    for _ in range(4):
        rows_in = _random_rows(rng, rng.randint(200, 600), low=_INT32_MIN, high=_INT32_MAX)
        rows = await _run(dut, rows_in)
        assert rows == streaming_top_k(rows_in, k=K)
