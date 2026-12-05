"""Run merge tree: FAN_IN sorted runs in, one sorted run out, golden-equal
to ``merge_sorted_row_runs`` with equal keys in input order, at one row per
cycle. Each input is driven by its own sender; an input with no run sends
one PAD with input_last."""

from __future__ import annotations

import os
import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import merge_sorted_row_runs
from dau_core.tests.cocotb_benches.dau_streaming_merge_sorter_tb import _decode
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _PAD_ROW, _row_bits

FAN_IN = int(os.environ.get("DAU_MERGE_FAN_IN", "8"))
_ROW_MASK = (1 << 128) - 1


async def _start(dut) -> None:
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start(start_high=False))
    dut.rst.value = 1
    dut.input_valid.value = 0
    dut.input_data.value = 0
    dut.input_last.value = 0
    dut.output_ready.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


class _Inputs:
    """The FAN_IN input ports, driven a queue of beats each. One process
    owns the packed signals, since several writing slices of one would race."""

    def __init__(self, dut, groups) -> None:
        self.dut = dut
        # per input: (row bits, last) for every beat of every merge, in order
        self.queues = [[] for _ in range(FAN_IN)]
        for runs in groups:
            assert len(runs) == FAN_IN
            for leaf, run in enumerate(runs):
                if not run:
                    self.queues[leaf].append((_PAD_ROW, 1))
                for index, row in enumerate(run):
                    self.queues[leaf].append((_row_bits(row), int(index == len(run) - 1)))

    async def drive(self, gaps: random.Random | None = None) -> None:
        dut = self.dut
        while any(self.queues):
            valid = data = last = 0
            for leaf, queue in enumerate(self.queues):
                if queue and (gaps is None or gaps.random() < 0.7):
                    valid |= 1 << leaf
                    data |= queue[0][0] << (128 * leaf)
                    last |= queue[0][1] << leaf
            dut.input_valid.value = valid
            dut.input_data.value = data
            dut.input_last.value = last
            await ReadOnly()
            ready = int(dut.input_ready.value)
            await RisingEdge(dut.clk)
            for leaf, queue in enumerate(self.queues):
                if (valid >> leaf) & (ready >> leaf) & 1:
                    queue.pop(0)
        dut.input_valid.value = 0


async def _collect(dut, merges: int, ready_pattern=(1,)) -> tuple[list[list[int]], int]:
    """The beats of ``merges`` merged runs, and the cycles from the first
    beat to the last."""
    out: list[list[int]] = [[]]
    first = last_tick = None
    for tick in range(1 << 20):
        ready = ready_pattern[tick % len(ready_pattern)]
        dut.output_ready.value = ready
        await ReadOnly()
        fired = ready == 1 and int(dut.output_valid.value) == 1
        beat, last = int(dut.output_data.value) & _ROW_MASK, int(dut.output_last.value)
        await RisingEdge(dut.clk)
        if fired:
            first = tick if first is None else first
            last_tick = tick
            out[-1].append(beat)
            if last:
                if len(out) == merges:
                    dut.output_ready.value = 0
                    return out, last_tick - first + 1
                out.append([])
    raise AssertionError("timed out collecting merged rows")


async def _run(dut, groups, *, ready_pattern=(1,), gaps: random.Random | None = None):
    inputs = _Inputs(dut, groups)
    send = cocotb.start_soon(inputs.drive(gaps))
    out, cycles = await _collect(dut, len(groups), ready_pattern)
    await send
    merged = []
    for beats in out:
        if beats == [_PAD_ROW]:
            beats = []
        assert _PAD_ROW not in beats
        merged.append([_decode(beat) for beat in beats])
    return merged, cycles


def _runs(rng: random.Random, lengths, *, low: int = -5, high: int = 5):
    """One sorted run per input, of the given lengths; the input index and
    the position in the run ride the payload."""
    return [
        sorted(((rng.randint(low, high), leaf, position, 0) for position in range(length)), key=lambda row: row[0])
        for leaf, length in enumerate(lengths)
    ]


def _renumber(runs):
    return [[(key, leaf, position, 0) for position, (key, leaf, _, _) in enumerate(run)] for run in runs]


@cocotb.test()
async def merged_runs_leave_at_one_row_per_cycle(dut):
    await _start(dut)
    rng = random.Random(FAN_IN * 3 + 1)
    runs = _renumber(_runs(rng, [256] * FAN_IN, low=-1000, high=1000))
    (merged,), cycles = await _run(dut, [runs])
    assert merged == merge_sorted_row_runs(runs)
    rows = 256 * FAN_IN
    assert cycles <= rows * 1.01 + 8, f"{rows} rows took {cycles} cycles"


@cocotb.test()
async def runs_of_every_length_match_the_golden(dut):
    await _start(dut)
    rng = random.Random(FAN_IN * 5 + 2)
    groups = [
        _renumber(_runs(rng, [rng.randint(0, 9) for _ in range(FAN_IN)])),
        _renumber(_runs(rng, [1] * FAN_IN)),
        _renumber(_runs(rng, [0] * (FAN_IN - 1) + [7])),
        _renumber(_runs(rng, [5] + [0] * (FAN_IN - 1))),
        _renumber(_runs(rng, [rng.randint(0, 40) for _ in range(FAN_IN)], low=-(1 << 31), high=(1 << 31) - 1)),
    ]
    merged, _ = await _run(dut, groups)
    assert merged == [merge_sorted_row_runs(runs) for runs in groups]


@cocotb.test()
async def equal_keys_leave_in_input_order(dut):
    await _start(dut)
    runs = [[(7, leaf, position, 0) for position in range(3)] for leaf in range(FAN_IN)]
    (merged,), _ = await _run(dut, [runs])
    assert merged == [row for run in runs for row in run]


@cocotb.test()
async def a_merge_of_no_rows_returns_one_pad(dut):
    await _start(dut)
    rng = random.Random(FAN_IN * 7 + 3)
    after = _renumber(_runs(rng, [2] * FAN_IN))
    merged, _ = await _run(dut, [[[] for _ in range(FAN_IN)], after])
    assert merged == [[], merge_sorted_row_runs(after)]


@cocotb.test()
async def slow_inputs_and_a_slow_reader_change_nothing(dut):
    await _start(dut)
    rng = random.Random(FAN_IN * 11 + 4)
    groups = [_renumber(_runs(rng, [rng.randint(0, 20) for _ in range(FAN_IN)])) for _ in range(3)]
    merged, _ = await _run(dut, groups, ready_pattern=(1, 0, 0, 1, 0), gaps=random.Random(9))
    assert merged == [merge_sorted_row_runs(runs) for runs in groups]
