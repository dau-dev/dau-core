"""Sort engine against the AXI RAM model: a table loaded through the
backdoor leaves sorted (ascending by key, equal keys in table order) in the
region the engine names, after the number of passes its CAPACITY and FAN_IN
give. The table index rides every row's payload, so a row out of place among
equal keys is caught."""

from __future__ import annotations

import math
import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import sort_bar_rows_by_key
from dau_core.tests.cocotb_benches.dau_streaming_merge_sorter_tb import _decode
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _row_bits

CAPACITY = int(os.environ.get("DAU_SORT_CAPACITY", "8"))
FAN_IN = int(os.environ.get("DAU_MERGE_FAN_IN", "4"))
_ROW_MASK = (1 << 128) - 1
# the RAM model's size, in beats
_MEM_BEATS = 16384


def _beat_rows(dut) -> int:
    return len(dut.bd_wdata) // 128


def _layout(dut) -> tuple[int, int, int]:
    """Byte addresses of the table and the two regions: a quarter of the
    RAM model each, which is on a 4 KiB boundary at every beat width."""
    quarter = _MEM_BEATS * _beat_rows(dut) * 16 // 4
    return 0, quarter, 2 * quarter


async def _start(dut) -> None:
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start(start_high=False))
    dut.rst.value = 1
    dut.start.value = 0
    dut.bd_write.value = 0
    dut.bd_index.value = 0
    dut.bd_wdata.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _load(dut, address: int, rows) -> None:
    per_beat = _beat_rows(dut)
    base = address // (per_beat * 16)
    for offset in range(0, len(rows), per_beat):
        beat = 0
        for slot, row in enumerate(rows[offset : offset + per_beat]):
            beat |= _row_bits(row) << (128 * slot)
        dut.bd_index.value = base + offset // per_beat
        dut.bd_wdata.value = beat
        dut.bd_write.value = 1
        await RisingEdge(dut.clk)
    dut.bd_write.value = 0
    await RisingEdge(dut.clk)


async def _read(dut, address: int, count: int):
    per_beat = _beat_rows(dut)
    base = address // (per_beat * 16)
    rows = []
    for index in range(math.ceil(count / per_beat)):
        dut.bd_index.value = base + index
        await ReadOnly()
        beat = int(dut.bd_rdata.value)
        await RisingEdge(dut.clk)
        rows.extend(_decode((beat >> (128 * slot)) & _ROW_MASK) for slot in range(per_beat))
    return rows[:count]


async def _sort(dut, rows):
    """The sorted rows, the passes taken and the cycles the sort ran."""
    table, region_a, region_b = _layout(dut)
    assert len(rows) * 16 <= region_a, "the table would run into region A"
    await _load(dut, table, rows)
    dut.table_address.value = table
    dut.row_count.value = len(rows)
    dut.region_a_address.value = region_a
    dut.region_b_address.value = region_b
    dut.start.value = 1
    await RisingEdge(dut.clk)
    dut.start.value = 0
    cycles = 0
    for cycles in range(1, 400_000):
        await ReadOnly()
        finished = int(dut.done.value) == 1
        await RisingEdge(dut.clk)
        if finished:
            break
    else:
        raise AssertionError(f"the sort of {len(rows)} rows did not finish")
    assert int(dut.error.value) == 0
    result = int(dut.result_address.value)
    assert result in (region_a, region_b)
    return await _read(dut, result, len(rows)), int(dut.passes.value), cycles


def _passes(count: int) -> int:
    """Run formation, then merges until one run is left."""
    runs, passes = math.ceil(count / CAPACITY), 1
    while runs > 1:
        runs, passes = math.ceil(runs / FAN_IN), passes + 1
    return passes


def _rows(rng: random.Random, count: int, *, low: int = -9, high: int = 9):
    return [(rng.randint(low, high), index, rng.randint(0, 99), -index) for index in range(count)]


@cocotb.test()
async def tables_of_every_shape_leave_sorted(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 101 + FAN_IN)
    group = CAPACITY * FAN_IN
    for count in (1, 3, CAPACITY, CAPACITY + 1, group - 1, group, group + 1, 2 * group + 5, group * FAN_IN, group * FAN_IN + CAPACITY + 3):
        rows = _rows(rng, count)
        result, passes, _ = await _sort(dut, rows)
        assert result == sort_bar_rows_by_key(rows), (CAPACITY, FAN_IN, count)
        assert passes == _passes(count), (count, passes)


@cocotb.test()
async def tables_already_in_order_either_way(dut):
    await _start(dut)
    count = 3 * CAPACITY * FAN_IN + 7
    for rows in ([(index, index, 0, 0) for index in range(count)], [(-index, index, 0, 0) for index in range(count)]):
        result, _, _ = await _sort(dut, rows)
        assert result == sort_bar_rows_by_key(rows)


@cocotb.test()
async def full_range_keys_sort_as_signed_integers(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 103 + FAN_IN)
    rows = _rows(rng, 2 * CAPACITY * FAN_IN + 9, low=-(1 << 31), high=(1 << 31) - 1)
    result, _, _ = await _sort(dut, rows)
    assert result == sort_bar_rows_by_key(rows)


@cocotb.test()
async def a_second_sort_reuses_the_regions(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 107 + FAN_IN)
    for count in (CAPACITY * FAN_IN + 11, 5, CAPACITY * FAN_IN * 2):
        rows = _rows(rng, count)
        result, _, _ = await _sort(dut, rows)
        assert result == sort_bar_rows_by_key(rows), count


@cocotb.test()
async def a_sort_costs_about_a_cycle_a_row_a_pass(dut):
    await _start(dut)
    rng = random.Random(CAPACITY * 109 + FAN_IN)
    count = CAPACITY * FAN_IN * FAN_IN
    rows = _rows(rng, count, low=-(1 << 20), high=1 << 20)
    result, passes, cycles = await _sort(dut, rows)
    assert result == sort_bar_rows_by_key(rows)
    dut._log.info("SORT rows=%d passes=%d cycles=%d cycles/row/pass=%.3f", count, passes, cycles, cycles / count / passes)
    # the RAM model stalls one cycle in eight on each channel and answers one
    # write burst at a time, so this is a ceiling on overhead, not the rate
    assert cycles <= count * passes * 2.0 + 2000, (count, passes, cycles)
