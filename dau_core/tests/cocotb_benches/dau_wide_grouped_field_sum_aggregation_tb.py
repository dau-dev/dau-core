"""Wide ordered grouped field sums: SLOTS whole quad rows per beat, the
groups of the 64-bit core (runs of equal keys, wherever a run falls across
slots and beats), of which only those passing the keep test are emitted;
golden-equal to ``kept_grouped_field_sum_rows``. Pads are neither rows nor
group boundaries; the last kept record carries ``output_last``, and a batch
that keeps nothing emits nothing."""

from __future__ import annotations

import random

import cocotb
from cocotb.utils import get_sim_time

from dau_core.operators import GROUP_KEEP_COUNT, PredicateOp, kept_grouped_field_sum_rows
from dau_core.tests.cocotb_benches.dau_field_sum_aggregation_tb import _collect_output, _expect_status, _start
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _PAD_ROW, _beats, _row_bits, _send_beats, _slots
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest


def _golden_words(rows, *, field_mask: int, keep=(0, 0, 0)) -> list[int]:
    keep_field, keep_op, keep_constant = keep
    return [
        word
        for group in kept_grouped_field_sum_rows(rows, field_mask=field_mask, keep_field=keep_field, keep_op=keep_op, keep_constant=keep_constant)
        for word in group.record_words()
    ]


def _configure(dut, *, field_mask: int, keep=(0, 0, 0)) -> None:
    keep_field, keep_op, keep_constant = keep
    dut.cfg_field_mask.value = field_mask
    dut.cfg_keep_field.value = keep_field
    dut.cfg_keep_op.value = int(keep_op)
    dut.cfg_keep_constant.value = keep_constant & ((1 << 64) - 1)


async def _run_beats(dut, beats, expected, *, ready_pattern=(1,)) -> list[int]:
    send = cocotb.start_soon(_send_beats(dut, beats))
    if not expected:
        await send
        await _expect_status(dut, error=False)
        return []
    words = await _collect_output(dut, ready_pattern, expect_words=len(expected))
    await send
    return words


async def _run(dut, rows, *, field_mask: int, keep=(0, 0, 0), ready_pattern=(1,)) -> list[int]:
    _configure(dut, field_mask=field_mask, keep=keep)
    expected = _golden_words(rows, field_mask=field_mask, keep=keep)
    return await _run_beats(dut, _beats(rows, _slots(dut)), expected, ready_pattern=ready_pattern)


def _runs(rng: random.Random, groups: int, *, longest: int, small: bool = False) -> list[tuple[int, int, int, int]]:
    """Rows in runs of equal keys, 1 to ``longest`` rows a run; a key may
    come back after others."""
    rows = []
    key = rng.randint(-50, 50)
    for _ in range(groups):
        key = rng.choice([key + rng.randint(1, 9), rng.randint(-(1 << 31), (1 << 31) - 1), key - rng.randint(1, 9)])
        key = max(-(1 << 31), min((1 << 31) - 1, key))
        for _ in range(rng.randint(1, longest)):
            bound = 50 if small else (1 << 31) - 1
            rows.append((key, rng.randint(-bound, bound), rng.randint(-bound, bound), rng.randint(-bound, bound)))
    return rows


@cocotb.test()
async def sustained_ingest_meets_registry_floor(dut):
    await _start(dut)
    slots = _slots(dut)
    # runs of three rows, none kept: the rate where few groups pass
    _configure(dut, field_mask=0b0010, keep=(1, PredicateOp.GT, 1 << 40))
    rows = [(index // 3, index, -index, 3) for index in range(256 * slots)]
    beats = _beats(rows, slots)
    await assert_sustained_ingest(
        dut,
        "wide-grouped-field-sum-aggregation",
        send=lambda: _send_beats(dut, beats),
        input_beats=len(beats),
        rows_per_beat=slots,
        params={"SLOTS": slots},
    )


@cocotb.test()
async def every_group_is_emitted_without_a_test(dut):
    await _start(dut)
    rng = random.Random(20261205)
    for longest in (1, 3, 7, 40):
        rows = _runs(rng, 60, longest=longest)  # ragged tails pad the last beat
        for mask in (0b0010, 0b1110, 0b1111, 0b0001):
            assert await _run(dut, rows, field_mask=mask) == _golden_words(rows, field_mask=mask)


@cocotb.test()
async def only_groups_passing_the_test_are_emitted(dut):
    await _start(dut)
    rng = random.Random(18)
    rows = _runs(rng, 200, longest=7, small=True)
    for keep in (
        (1, PredicateOp.GT, 60),
        (1, PredicateOp.LE, -20),
        (3, PredicateOp.GE, 0),
        (2, PredicateOp.NE, 0),
        (0, PredicateOp.LT, 0),
        (GROUP_KEEP_COUNT, PredicateOp.EQ, 7),
        (GROUP_KEEP_COUNT, PredicateOp.GT, 4),
    ):
        expected = _golden_words(rows, field_mask=0b0010, keep=keep)
        assert expected, f"the test {keep} keeps nothing, so it checks nothing"
        assert await _run(dut, rows, field_mask=0b0010, keep=keep) == expected


@cocotb.test()
async def the_tested_field_need_not_be_emitted(dut):
    await _start(dut)
    rng = random.Random(4)
    rows = _runs(rng, 120, longest=5, small=True)
    keep = (3, PredicateOp.GT, 30)
    assert await _run(dut, rows, field_mask=0b0110, keep=keep) == _golden_words(rows, field_mask=0b0110, keep=keep)


@cocotb.test()
async def a_group_spans_many_beats(dut):
    await _start(dut)
    slots = _slots(dut)
    rows = [(5, 1 << 30, -(1 << 30), 7)] * (9 * slots + 1) + [(6, 1, 2, 3)] * 2 + [(5, 4, 5, 6)] * (3 * slots)
    for keep in ((0, 0, 0), (GROUP_KEEP_COUNT, PredicateOp.GT, 2), (1, PredicateOp.GT, 1 << 33)):
        assert await _run(dut, rows, field_mask=0b1110, keep=keep) == _golden_words(rows, field_mask=0b1110, keep=keep)


@cocotb.test()
async def the_last_kept_record_closes_the_stream(dut):
    await _start(dut)
    # the last group fails the test, so an earlier record carries output_last
    rows = [(1, 10, 0, 0)] * 3 + [(2, 1, 0, 0)] * 2 + [(3, 10, 0, 0)] * 4 + [(4, 1, 0, 0)] * 5
    keep = (1, PredicateOp.GE, 30)
    expected = _golden_words(rows, field_mask=0b0010, keep=keep)
    assert len(expected) == 2 * 3
    assert await _run(dut, rows, field_mask=0b0010, keep=keep) == expected


@cocotb.test()
async def a_batch_keeping_nothing_emits_no_record(dut):
    await _start(dut)
    rng = random.Random(9)
    rows = _runs(rng, 40, longest=4, small=True)
    keep = (1, PredicateOp.GT, 1 << 20)
    assert await _run(dut, rows, field_mask=0b0010, keep=keep) == []
    assert await _run(dut, rows, field_mask=0b0010) == _golden_words(rows, field_mask=0b0010)


@cocotb.test()
async def pads_are_neither_rows_nor_boundaries(dut):
    await _start(dut)
    slots = _slots(dut)
    rng = random.Random(31)
    rows = _runs(rng, 50, longest=6, small=True)
    # pads anywhere: inside a run, between runs, and as whole beats
    spread = []
    for row in rows:
        spread.extend([None] * rng.choice([0, 0, 0, 1, 2, slots]))
        spread.append(row)
    spread.extend([None] * (-len(spread) % slots))
    beats = []
    for start in range(0, len(spread), slots):
        beat = 0
        for slot, row in enumerate(spread[start : start + slots]):
            beat |= (_PAD_ROW if row is None else _row_bits(row)) << (128 * slot)
        beats.append(beat)
    for keep in ((0, 0, 0), (GROUP_KEEP_COUNT, PredicateOp.GE, 3)):
        _configure(dut, field_mask=0b1010, keep=keep)
        expected = _golden_words(rows, field_mask=0b1010, keep=keep)
        assert await _run_beats(dut, beats, expected) == expected


@cocotb.test()
async def an_all_pad_batch_emits_no_record(dut):
    await _start(dut)
    _configure(dut, field_mask=0b0010)
    await _send_beats(dut, [(1 << (128 * _slots(dut))) - 1] * 3)
    await _expect_status(dut, error=False)
    rows = [(1, 2, 3, 4), (1, 5, 6, 7), (2, 8, 9, 10)]
    assert await _run(dut, rows, field_mask=0b0010) == _golden_words(rows, field_mask=0b0010)


@cocotb.test()
async def a_batch_starts_with_no_group_open(dut):
    await _start(dut)
    first = [(7, 1, 1, 1)] * 5
    second = [(7, 2, 2, 2)] * 3  # the same key must not continue the first batch's group
    await _run(dut, first, field_mask=0b0010)
    assert await _run(dut, second, field_mask=0b0010) == _golden_words(second, field_mask=0b0010)


@cocotb.test()
async def backpressured_records_drain_stably(dut):
    await _start(dut)
    rng = random.Random(3)
    rows = _runs(rng, 70, longest=5, small=True)
    for keep in ((0, 0, 0), (1, PredicateOp.GT, 20)):
        expected = _golden_words(rows, field_mask=0b1110, keep=keep)
        assert await _run(dut, rows, field_mask=0b1110, keep=keep, ready_pattern=(1, 0, 0, 1, 0)) == expected


@cocotb.test()
async def a_sum_the_mask_leaves_out_costs_no_cycle(dut):
    await _start(dut)
    groups = 100
    rows = [(key, 1, 2, 3) for key in range(groups)]
    cycles = {}
    for mask in (0b0010, 0b1111):
        started = get_sim_time("ns")
        assert await _run(dut, rows, field_mask=mask) == _golden_words(rows, field_mask=mask)
        cycles[mask] = (get_sim_time("ns") - started) / 10
    # three words fewer a record
    assert cycles[0b1111] - cycles[0b0010] >= 3 * (groups - 1), cycles


@cocotb.test()
async def one_group_past_the_cap_invalidates_the_batch(dut):
    await _start(dut)
    cap = int(dut.MAX_GROUPS.value)
    slots = _slots(dut)
    exact = [(key, 1, 0, 0) for key in range(cap)]
    # the group past the cap closes mid-batch, with beats still to drain,
    # and as the batch's last group
    for rows in (exact + [(cap, 1, 0, 0)] * 2 + [(cap + 1, 1, 0, 0)] * (5 * slots), exact + [(cap, 1, 0, 0)]):
        _configure(dut, field_mask=0b0010)
        dut.output_ready.value = 1
        # the error waits for the batch's last beat, so the beats go first
        await _send_beats(dut, _beats(rows, slots))
        await _expect_status(dut, error=True, code=3)
        dut.output_ready.value = 0
    # a test that keeps fewer is not held to the rows' group count
    keep = (0, PredicateOp.LT, 5)
    over = exact + [(cap, 1, 0, 0)] * 3
    assert await _run(dut, over, field_mask=0b0010, keep=keep) == _golden_words(over, field_mask=0b0010, keep=keep)
    # exactly the cap is an answer
    assert await _run(dut, exact, field_mask=0b0010) == _golden_words(exact, field_mask=0b0010)


@cocotb.test()
async def a_bad_configuration_drains_and_reports_config_error(dut):
    await _start(dut)
    rows = [(1, 2, 3, 4)] * (3 * _slots(dut))
    for field_mask, keep in ((0, (0, 0, 0)), (0b0010, (5, PredicateOp.GT, 0)), (0b0010, (1, 7, 0))):
        _configure(dut, field_mask=field_mask, keep=keep)
        send = cocotb.start_soon(_send_beats(dut, _beats(rows, _slots(dut))))
        await _expect_status(dut, error=True, code=1)
        await send
    assert await _run(dut, rows, field_mask=0b0010) == _golden_words(rows, field_mask=0b0010)
