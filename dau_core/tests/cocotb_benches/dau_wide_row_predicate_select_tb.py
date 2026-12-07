"""Wide-lane predicate select: every non-pad row has one field rewritten
with one of two constants by the three-term predicate, golden-equal to
``select_rows_by_predicate``; pads pass untouched."""

from __future__ import annotations

import random

import cocotb
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import (
    FilterErrorCode,
    PredicateCombine,
    PredicateOp,
    RowField,
    RowPredicateConfig,
    RowPredicateTerm,
    select_rows_by_predicate,
)
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _PAD_ROW, _beats, _row_bits, _send_beats, _slots
from dau_core.tests.cocotb_benches.dau_wide_row_predicate_filter_tb import (
    _MASK32,
    _all_pad_beat,
    _decode_row,
    _drive_config,
    _expect_error,
    _random_row,
    _start as _start_filter,
)
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest

_LATE = RowPredicateConfig(term0=RowPredicateTerm(field=RowField.AUX0, op=PredicateOp.LT, constant=0))


def _drive(dut, config: RowPredicateConfig, *, dst: RowField, true_value: int, false_value: int) -> None:
    _drive_config(dut, config)
    dut.cfg_dst_field.value = int(dst)
    dut.cfg_true_value.value = true_value & _MASK32
    dut.cfg_false_value.value = false_value & _MASK32


async def _start(dut) -> None:
    dut.cfg_dst_field.value = 0
    dut.cfg_true_value.value = 0
    dut.cfg_false_value.value = 0
    await _start_filter(dut)


def _expected_beats(input_beats, slots: int, config: RowPredicateConfig, **select) -> list[int]:
    expected = []
    for beat in input_beats:
        rewritten = beat
        for slot in range(slots):
            shift = 128 * slot
            bits = (beat >> shift) & _PAD_ROW
            if bits != _PAD_ROW:
                [row] = select_rows_by_predicate([_decode_row(bits)], config, **select)
                rewritten = (rewritten & ~(_PAD_ROW << shift)) | (_row_bits(row) << shift)
        expected.append(rewritten)
    return expected


async def _run(dut, input_beats, config: RowPredicateConfig, *, ready_pattern=(1,), **select) -> list[int]:
    _drive(dut, config, **select)
    send = cocotb.start_soon(_send_beats(dut, input_beats))
    beats: list[int] = []
    for cycle in range(20000):
        ready = ready_pattern[cycle % len(ready_pattern)]
        dut.output_ready.value = ready
        await ReadOnly()
        fired = ready == 1 and int(dut.output_valid.value) == 1
        beat, last = int(dut.output_data.value), int(dut.output_last.value)
        await RisingEdge(dut.clk)
        if fired:
            beats.append(beat)
            if last:
                break
    else:
        raise AssertionError("timed out collecting the rewritten beats")
    await send
    dut.output_ready.value = 0
    assert beats == _expected_beats(input_beats, _slots(dut), config, **select)
    return beats


@cocotb.test()
async def sustained_ingest_meets_registry_floor(dut):
    await _start(dut)
    slots = _slots(dut)
    _drive(dut, _LATE, dst=RowField.AUX0, true_value=1, false_value=0)
    rows = [(index, index + 1, index - 300, index + 3) for index in range(256 * slots)]
    beats = _beats(rows, slots)
    await assert_sustained_ingest(
        dut,
        "wide-row-predicate-select",
        send=lambda: _send_beats(dut, beats),
        input_beats=len(beats),
        rows_per_beat=slots,
        params={"SLOTS": slots},
    )


@cocotb.test()
async def every_row_is_rewritten_by_the_predicate_under_backpressure(dut):
    await _start(dut)
    rng = random.Random(0x5E1EC7)
    rows = [_random_row(rng) for _ in range(9 * _slots(dut) + 1)]  # a ragged tail pads the last beat
    config = RowPredicateConfig(
        term0=RowPredicateTerm(field=RowField.KEY, op=PredicateOp.GE, constant=0),
        combine01=PredicateCombine.OR,
        term1=RowPredicateTerm(field=RowField.VALUE, op=PredicateOp.LT, constant=0),
        combine2=PredicateCombine.AND,
        term2=RowPredicateTerm(field=RowField.AUX1, op=PredicateOp.NE, constant=0),
    )
    for dst in RowField:
        await _run(dut, _beats(rows, _slots(dut)), config, ready_pattern=(1, 0, 0), dst=dst, true_value=1, false_value=2)


@cocotb.test()
async def the_destination_may_be_a_field_the_predicate_tests(dut):
    await _start(dut)
    rows = [(1, 2, -5, 4), (1, 2, 5, 4), (1, 2, 0, 4), (7, 7, -(1 << 31), 7)]
    beats = await _run(dut, _beats(rows, _slots(dut)), _LATE, dst=RowField.AUX0, true_value=1, false_value=0)
    flags = [
        _decode_row((beat >> (128 * slot)) & _PAD_ROW)[2]
        for beat in beats
        for slot in range(_slots(dut))
        if (beat >> (128 * slot)) & _PAD_ROW != _PAD_ROW
    ]
    assert flags == [1, 0, 0, 1]


@cocotb.test()
async def the_two_values_are_any_signed_constants(dut):
    await _start(dut)
    rng = random.Random(21)
    rows = [_random_row(rng) for _ in range(3 * _slots(dut))]
    config = RowPredicateConfig(
        term0=RowPredicateTerm(field=RowField.VALUE, op=PredicateOp.GE, constant=-1000),
        combine01=PredicateCombine.AND,
        term1=RowPredicateTerm(field=RowField.VALUE, op=PredicateOp.LE, constant=1 << 30),
    )
    await _run(dut, _beats(rows, _slots(dut)), config, dst=RowField.KEY, true_value=-7, false_value=(1 << 31) - 1)


@cocotb.test()
async def pads_pass_untouched_and_are_not_evaluated(dut):
    await _start(dut)
    slots = _slots(dut)
    rows = [(7, 8, -9, 10)]
    input_beats = [_all_pad_beat(slots), *_beats(rows, slots), _all_pad_beat(slots)]
    beats = await _run(dut, input_beats, _LATE, dst=RowField.AUX0, true_value=1, false_value=0)
    assert beats[0] == beats[-1] == _all_pad_beat(slots)


@cocotb.test()
async def back_to_back_batches_relatch_config(dut):
    await _start(dut)
    rows = [(-3, 10, 1, 2), (4, 20, -3, 4), (8, -30, 5, 6)]
    await _run(dut, _beats(rows, _slots(dut)), _LATE, dst=RowField.AUX0, true_value=1, false_value=0)
    other = RowPredicateConfig(term0=RowPredicateTerm(field=RowField.VALUE, op=PredicateOp.LE, constant=0))
    await _run(dut, _beats(rows, _slots(dut)), other, dst=RowField.AUX1, true_value=5, false_value=9)


@cocotb.test()
async def invalid_config_drains_and_reports_error(dut):
    await _start(dut)
    rows = [(index, index + 1, index + 2, index + 3) for index in range(2 * _slots(dut) + 1)]
    _drive(dut, _LATE, dst=RowField.AUX0, true_value=1, false_value=0)
    dut.cfg_op0.value = 0
    dut.output_ready.value = 1
    await _send_beats(dut, _beats(rows, _slots(dut)))
    await _expect_error(dut, FilterErrorCode.CONFIG)
    assert int(dut.output_valid.value) == 0
    await _run(dut, _beats(rows, _slots(dut)), _LATE, dst=RowField.AUX0, true_value=1, false_value=0)
