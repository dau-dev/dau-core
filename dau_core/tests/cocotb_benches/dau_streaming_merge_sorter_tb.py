"""Streaming merge sorter: quad rows in, the same rows out in sorted runs of
CAPACITY, golden-equal to ``sort_rows_in_runs``, at one row per cycle
whatever the order of the keys. The arrival index rides every payload, so a
row out of place among equal keys is caught."""

from __future__ import annotations

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import sort_rows_in_runs
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _PAD_ROW, _row_bits, _send_beats
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest

CAPACITY = int(os.environ.get("DAU_SORT_CAPACITY", "8"))
_INT32_MIN, _INT32_MAX = -(1 << 31), (1 << 31) - 1


async def _start(dut) -> None:
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start(start_high=False))
    dut.rst.value = 1
    dut.input_valid.value = 0
    dut.input_data.value = 0
    dut.input_last.value = 0
    dut.output_ready.value = 0
    dut.status_ready.value = 1
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


def _signed32(value: int) -> int:
    return value - (1 << 32) if value >= 1 << 31 else value


def _decode(beat: int) -> tuple[int, int, int, int]:
    return tuple(_signed32((beat >> (32 * field)) & 0xFFFF_FFFF) for field in range(4))


async def _collect(dut, ready_pattern=(1,)) -> list[int]:
    """Every beat up to and including the one with output_last."""
    beats = []
    for tick in range(64 * 4096):
        ready = ready_pattern[tick % len(ready_pattern)]
        dut.output_ready.value = ready
        await ReadOnly()
        fired = ready == 1 and int(dut.output_valid.value) == 1
        beat, last = int(dut.output_data.value), int(dut.output_last.value)
        assert int(dut.status_valid.value) == 0, "the sorter has no error to report"
        await RisingEdge(dut.clk)
        if fired:
            beats.append(beat)
            if last:
                dut.output_ready.value = 0
                # the count registers the last row on this edge
                await ReadOnly()
                await RisingEdge(dut.clk)
                return beats
    raise AssertionError("timed out collecting sorted rows")


async def _run(dut, rows, *, ready_pattern=(1,), beats=None):
    """The rows the sorter returns for ``rows`` (or for ``beats`` as given),
    with a closing PAD beat dropped."""
    beats = [_row_bits(row) for row in rows] if beats is None else beats
    send = cocotb.start_soon(_send_beats(dut, beats))
    out = await _collect(dut, ready_pattern)
    await send
    if out[-1] == _PAD_ROW:
        out = out[:-1]
    assert _PAD_ROW not in out, "a PAD left ahead of the batch's end"
    rows_out = [_decode(beat) for beat in out]
    assert int(dut.sorted_count.value) == len(rows_out)
    return rows_out


def _rows(rng: random.Random, count: int, *, low: int = -6, high: int = 6):
    return [(rng.randint(low, high), index, rng.randint(0, 99), -index) for index in range(count)]


@cocotb.test()
async def sustained_ingest_meets_registry_floor(dut):
    """Descending keys: every pair takes its second run whole before its
    first, which is when the first FIFO is fullest."""
    await _start(dut)
    rows = [(-index, index, 0, 0) for index in range(max(1024, 8 * CAPACITY))]
    beats = [_row_bits(row) for row in rows]
    await assert_sustained_ingest(
        dut,
        "streaming-merge-sorter",
        send=lambda: _send_beats(dut, beats),
        input_beats=len(beats),
        params={"CAPACITY": CAPACITY},
        ready_signal_names=("output_ready",),
    )


@cocotb.test()
async def runs_match_the_golden_at_every_length(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 31 + 7)
    for count in (1, 2, 3, CAPACITY - 1, CAPACITY, CAPACITY + 1, 2 * CAPACITY, 3 * CAPACITY + 5, 5 * CAPACITY - 1):
        rows_in = _rows(rng, count)
        assert await _run(dut, rows_in) == sort_rows_in_runs(rows_in, capacity=CAPACITY), (CAPACITY, count)


@cocotb.test()
async def one_run_is_fully_sorted_and_stable(dut):
    await _start(dut)
    rows_in = [(index % 3, index, 0, 0) for index in range(CAPACITY)]
    rows = await _run(dut, rows_in)
    assert rows == sorted(rows_in, key=lambda row: row[0])
    assert [row[1] for row in rows if row[0] == 0] == sorted(row[1] for row in rows_in if row[0] == 0)


@cocotb.test()
async def keys_already_in_order_either_way(dut):
    await _start(dut)
    count = 3 * CAPACITY + 1
    for rows_in in ([(index, index, 0, 0) for index in range(count)], [(-index, index, 0, 0) for index in range(count)]):
        assert await _run(dut, rows_in) == sort_rows_in_runs(rows_in, capacity=CAPACITY)


@cocotb.test()
async def signed_keys_order_as_integers(dut):
    await _start(dut)
    rows_in = [(-1, 0, 0, 0), (1, 1, 0, 0), (_INT32_MIN, 2, 0, 0), (_INT32_MAX, 3, 0, 0), (0, 4, 0, 0)]
    assert await _run(dut, rows_in) == sort_rows_in_runs(rows_in, capacity=CAPACITY)


@cocotb.test()
async def pads_are_dropped_and_do_not_count_toward_a_run(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 37 + 1)
    rows_in = _rows(rng, 2 * CAPACITY + 3)
    beats = []
    for index, row in enumerate(rows_in):
        beats.append(_row_bits(row))
        if index % 3 == 1:
            beats.append(_PAD_ROW)
    assert await _run(dut, rows_in, beats=beats) == sort_rows_in_runs(rows_in, capacity=CAPACITY)


@cocotb.test()
async def a_batch_that_ends_on_a_pad_closes_on_its_last_row_or_a_pad(dut):
    """The end of the batch joins the last run when that run has no partner,
    and leaves as a PAD beat when every run has one (whole runs)."""
    await _start(dut)
    rng = random.Random(CAPACITY * 41 + 3)
    for count in (1, CAPACITY, CAPACITY + 1, 2 * CAPACITY):
        rows_in = _rows(rng, count)
        send = cocotb.start_soon(_send_beats(dut, [*(_row_bits(row) for row in rows_in), _PAD_ROW]))
        out = await _collect(dut)
        await send
        assert (out[-1] == _PAD_ROW) == (count % CAPACITY == 0), count
        rows_out = [_decode(beat) for beat in out if beat != _PAD_ROW]
        assert rows_out == sort_rows_in_runs(rows_in, capacity=CAPACITY), count
        assert int(dut.sorted_count.value) == count


@cocotb.test()
async def a_batch_of_pads_returns_one_pad(dut):
    await _start(dut)
    send = cocotb.start_soon(_send_beats(dut, [_PAD_ROW, _PAD_ROW, _PAD_ROW]))
    out = await _collect(dut)
    await send
    assert out == [_PAD_ROW]
    assert int(dut.sorted_count.value) == 0
    # and the next batch is sorted as if it were the first
    rows_in = [(2, 0, 0, 0), (1, 1, 0, 0)]
    assert await _run(dut, rows_in) == [(1, 1, 0, 0), (2, 0, 0, 0)]


@cocotb.test()
async def back_to_back_batches_do_not_share_a_run(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 43 + 5)
    for count in (CAPACITY + 3, 1, 2 * CAPACITY, CAPACITY - 1):
        rows_in = _rows(rng, count)
        assert await _run(dut, rows_in) == sort_rows_in_runs(rows_in, capacity=CAPACITY), count


@cocotb.test()
async def a_slow_reader_changes_nothing(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 47 + 9)
    rows_in = _rows(rng, 4 * CAPACITY + 3)
    assert await _run(dut, rows_in, ready_pattern=(1, 0, 0, 1, 0)) == sort_rows_in_runs(rows_in, capacity=CAPACITY)
    rows_in = _rows(rng, 2 * CAPACITY + 1, low=_INT32_MIN, high=_INT32_MAX)
    assert await _run(dut, rows_in, ready_pattern=(0, 0, 0, 1)) == sort_rows_in_runs(rows_in, capacity=CAPACITY)
