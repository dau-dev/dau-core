from __future__ import annotations

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import UnpackErrorCode, UnpackFieldSpec, unpack_rows
from dau_core.tests.cocotb_benches.dau_row_unpack_slots_tb import (
    PAD_PACKED,
    PAD_ROW,
    SLOTS,
    _beats,
    _collect_output,
    _decode_row,
    _send_beats,
    _split_beat,
)
from dau_core.tests.cocotb_benches.dau_row_unpack_tb import _Q1_SPECS, _Q6_SPECS, _pack, _random_field

# LAYOUTS = 2: the core holds two sets of field descriptors and cfg_layout
# picks one per batch. The two layouts here disagree on every field's offset
# and width, so a batch read in the other layout cannot match its golden.
_LAYOUTS = (_Q6_SPECS, _Q1_SPECS)


@cocotb.test()
async def each_batch_is_read_in_the_layout_it_names(dut):
    await _start(dut)
    rng = random.Random(20261212)
    for layout in (0, 1, 1, 0):
        specs = _LAYOUTS[layout]
        words = [_pack(specs, tuple(_random_field(rng, spec) for spec in specs)) for _ in range(4 * SLOTS)]
        assert await _run(dut, words, layout) == unpack_rows(words, specs), f"layout {layout}"


@cocotb.test()
async def the_layout_is_sampled_at_the_first_row(dut):
    """cfg_layout moving while a batch is open must not re-slice its rows."""
    await _start(dut)
    rng = random.Random(3)
    words = [_pack(_Q6_SPECS, tuple(_random_field(rng, spec) for spec in _Q6_SPECS)) for _ in range(6 * SLOTS)]
    dut.cfg_layout.value = 0
    send = cocotb.start_soon(_send_beats(dut, _beats(words)))
    flip = cocotb.start_soon(_flip_after_first_beat(dut))
    collected = await _collect_output(dut, (1, 0, 1), expect_beats=len(words) // SLOTS)
    await send
    await flip
    assert [_decode_row(row) for beat in collected for row in _split_beat(beat)] == unpack_rows(words, _Q6_SPECS)


@cocotb.test()
async def a_pad_passes_through_in_either_layout(dut):
    if SLOTS == 1:
        return  # no pad at one row a beat
    for layout, specs in enumerate(_LAYOUTS):
        await _start(dut)
        rng = random.Random(11 + layout)
        words = [_pack(specs, tuple(_random_field(rng, spec) for spec in specs)) for _ in range(SLOTS + 1)]
        pads = (-len(words)) % SLOTS
        dut.cfg_layout.value = layout
        send = cocotb.start_soon(_send_beats(dut, _beats(words + [PAD_PACKED] * pads)))
        collected = await _collect_output(dut, (1,), expect_beats=(len(words) + pads) // SLOTS)
        await send
        raw = [row for beat in collected for row in _split_beat(beat)]
        assert raw[-pads:] == [PAD_ROW] * pads
        assert [_decode_row(row) for row in raw[:-pads]] == unpack_rows(words, specs)


@cocotb.test()
async def a_layout_the_core_does_not_hold_is_a_config_error(dut):
    await _start(dut)
    assert await _status_of(dut, layout=2) == (1, int(UnpackErrorCode.CONFIG))


@cocotb.test()
async def a_bad_layout_refuses_only_the_batches_that_name_it(dut):
    await _start(dut)
    # layout 1's first field has no width; layout 0 is the q6 layout
    _drive_layouts(dut, (_Q6_SPECS, [UnpackFieldSpec(offset=0, width=1)] * 4))
    dut.cfg_field0_width.value = _Q6_SPECS[0].width
    rng = random.Random(5)
    words = [_pack(_Q6_SPECS, tuple(_random_field(rng, spec) for spec in _Q6_SPECS)) for _ in range(2 * SLOTS)]
    assert await _run(dut, words, 0) == unpack_rows(words, _Q6_SPECS)
    assert await _status_of(dut, layout=1) == (1, int(UnpackErrorCode.CONFIG))
    assert await _run(dut, words, 0) == unpack_rows(words, _Q6_SPECS)


def _drive_layouts(dut, layouts) -> None:
    """Layout l's descriptors at [6*l +: 6] of each port, its signed bit at [l]."""
    for field in range(4):
        getattr(dut, f"cfg_field{field}_offset").value = sum(specs[field].offset << (6 * index) for index, specs in enumerate(layouts))
        getattr(dut, f"cfg_field{field}_width").value = sum(specs[field].width << (6 * index) for index, specs in enumerate(layouts))
        getattr(dut, f"cfg_field{field}_signed").value = sum(int(specs[field].signed) << index for index, specs in enumerate(layouts))


async def _start(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start(start_high=False))
    dut.rst.value = 1
    _drive_layouts(dut, _LAYOUTS)
    dut.cfg_layout.value = 0
    dut.cfg_bypass.value = 0
    dut.input_valid.value = 0
    dut.input_data.value = 0
    dut.input_last.value = 0
    dut.output_ready.value = 0
    dut.status_ready.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _run(dut, words, layout: int):
    dut.cfg_layout.value = layout
    send = cocotb.start_soon(_send_beats(dut, _beats(words)))
    collected = await _collect_output(dut, (1,), expect_beats=len(words) // SLOTS)
    await send
    return [_decode_row(row) for beat in collected for row in _split_beat(beat)]


async def _flip_after_first_beat(dut) -> None:
    while True:
        await ReadOnly()
        fired = int(dut.input_valid.value) == 1 and int(dut.input_ready.value) == 1
        await RisingEdge(dut.clk)
        if fired:
            dut.cfg_layout.value = 1
            return


async def _status_of(dut, *, layout: int) -> tuple[int, int]:
    """The close-out of one beat sent with ``cfg_layout`` at ``layout``."""
    dut.cfg_layout.value = layout
    send = cocotb.start_soon(_send_beats(dut, [0]))
    dut.status_ready.value = 1
    code = None
    for _ in range(256):
        await ReadOnly()
        if int(dut.status_valid.value) == 1:
            code = (int(dut.status_error.value), int(dut.status_error_code.value))
        await RisingEdge(dut.clk)
        if code is not None:
            break
    dut.status_ready.value = 0
    await send
    assert code is not None, "no close-out"
    return code
