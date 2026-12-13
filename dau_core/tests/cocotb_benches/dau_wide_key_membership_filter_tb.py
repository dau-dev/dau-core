"""Wide-lane key membership filter: a LOAD batch writes the build set's
image, and PROBE batches are golden-equal to ``filter_rows_by_membership``."""

from __future__ import annotations

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import (
    MembershipBuildSet,
    MembershipErrorCode,
    MembershipKind,
    MembershipMode,
    filter_rows_by_membership,
)
from dau_core.tests.cocotb_benches.dau_wide_field_sum_aggregation_tb import _PAD_ROW, _beats, _row_bits, _send_beats, _slots
from dau_core.tests.cocotb_benches.dau_wide_row_predicate_filter_tb import (
    _all_pad_beat,
    _collect_output,
    _decode_non_pad_rows,
    _decode_row,
    _expect_error,
)
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest

KEY_SPACE = 4096


@cocotb.test()
async def probe_before_any_load_reads_an_empty_set(dut):
    # first: a reset does not clear the bitmap, so every later test probes
    # what the test before it loaded
    await _start(dut)
    rows = [(key, key + 1, key + 2, key + 3) for key in range(3 * _slots(dut) + 1)]
    empty = MembershipBuildSet.from_keys((), key_space=KEY_SPACE)

    semi = await _probe(dut, rows, empty, MembershipMode.SEMI)
    anti = await _probe(dut, rows, empty, MembershipMode.ANTI)

    assert semi == [] and anti == rows


@cocotb.test()
async def sustained_ingest_meets_registry_floor(dut):
    await _start(dut)
    slots = _slots(dut)
    await _load(dut, MembershipBuildSet.from_keys(range(0, KEY_SPACE, 2), key_space=KEY_SPACE))
    _drive_config(dut, load=False, mode=MembershipMode.SEMI)
    rows = [(index % KEY_SPACE, index + 1, index + 2, index + 3) for index in range(256 * slots)]
    beats = _beats(rows, slots)
    await assert_sustained_ingest(
        dut,
        "wide-key-membership-filter",
        send=lambda: _send_beats(dut, beats),
        input_beats=len(beats),
        rows_per_beat=slots,
        params={"SLOTS": slots},
    )


@cocotb.test()
async def random_ragged_rows_match_golden_under_backpressure(dut):
    await _start(dut)
    rng = random.Random(0x3E3B)
    build = MembershipBuildSet.from_keys(rng.sample(range(KEY_SPACE), KEY_SPACE // 3), key_space=KEY_SPACE)
    await _load(dut, build)
    rows = [_random_row(rng) for _ in range(9 * _slots(dut) + 1)]

    for mode in (MembershipMode.SEMI, MembershipMode.ANTI):
        decoded = await _probe(dut, rows, build, mode, ready_pattern=(1, 0, 0))
        assert decoded, "the rows exercise both outcomes"
        assert len(decoded) < len(rows)


@cocotb.test()
async def keys_outside_the_key_space_are_non_members(dut):
    await _start(dut)
    build = MembershipBuildSet.from_keys(range(KEY_SPACE), key_space=KEY_SPACE)
    await _load(dut, build)
    rows = [(key, 1, 2, 3) for key in (0, KEY_SPACE - 1, KEY_SPACE, KEY_SPACE + 64, -1, -KEY_SPACE, (1 << 31) - 1, -(1 << 31))]

    semi = await _probe(dut, rows, build, MembershipMode.SEMI)
    anti = await _probe(dut, rows, build, MembershipMode.ANTI)

    assert semi == rows[:2] and anti == rows[2:]


@cocotb.test()
async def pads_pass_untouched_and_are_not_looked_up(dut):
    await _start(dut)
    slots = _slots(dut)
    # an all-ones row's key is -1: a non-member, which anti mode keeps
    build = MembershipBuildSet.from_keys((7,), key_space=KEY_SPACE)
    await _load(dut, build)
    rows = [(7, 8, 9, 10)]
    input_beats = [*_beats(rows, slots), _all_pad_beat(slots)]

    for mode in (MembershipMode.SEMI, MembershipMode.ANTI):
        _drive_config(dut, load=False, mode=mode)
        sender = cocotb.start_soon(_send_beats(dut, input_beats))
        output_beats = await _collect_output(dut, (1,), expect_beats=len(input_beats))
        await sender
        assert output_beats[-1] == _all_pad_beat(slots)
        assert _decode_non_pad_rows(output_beats, slots) == filter_rows_by_membership(rows, build, mode=mode)
        assert int(dut.selected_count.value) == int(mode == MembershipMode.SEMI)


@cocotb.test()
async def a_second_load_replaces_the_set(dut):
    await _start(dut)
    rows = [(key, 0, 0, 0) for key in range(0, KEY_SPACE, 37)]
    for members in (range(0, KEY_SPACE, 2), range(1, KEY_SPACE, 2), ()):
        build = MembershipBuildSet.from_keys(members, key_space=KEY_SPACE)
        await _load(dut, build)
        await _probe(dut, rows, build, MembershipMode.SEMI)


@cocotb.test()
async def an_image_of_the_wrong_length_reports_a_load_error(dut):
    await _start(dut)
    build = MembershipBuildSet.from_keys(range(KEY_SPACE), key_space=KEY_SPACE)
    image = _image_beats(build, _slots(dut))
    _drive_config(dut, load=True, mode=MembershipMode.SEMI)
    for beats in (image[:-1], [*image, 0], [*image, 0, 0]):
        await _send_beats(dut, beats)
        await _expect_error(dut, MembershipErrorCode.LOAD)
        assert int(dut.output_valid.value) == 0
    # the core takes the next image after an error
    await _load(dut, build)
    assert await _probe(dut, [(5, 0, 0, 0)], build, MembershipMode.SEMI) == [(5, 0, 0, 0)]


@cocotb.test()
async def an_unbuilt_kind_drains_and_reports_a_config_error(dut):
    await _start(dut)
    rows = [(index, index + 1, index + 2, index + 3) for index in range(2 * _slots(dut) + 1)]
    for load in (False, True):
        _drive_config(dut, load=load, mode=MembershipMode.SEMI)
        dut.cfg_kind.value = int(MembershipKind.BLOOM)
        dut.output_ready.value = 1
        await _send_beats(dut, _beats(rows, _slots(dut)))
        await _expect_error(dut, MembershipErrorCode.CONFIG)
        assert int(dut.output_valid.value) == 0
        assert int(dut.selected_count.value) == 0


def _random_row(rng: random.Random) -> tuple[int, int, int, int]:
    """A row whose key is in the key space three times in four."""
    low, high = -(1 << 31), (1 << 31) - 1
    key = rng.randrange(KEY_SPACE) if rng.randrange(4) else rng.randint(low, high)
    return (key, rng.randint(low, high), rng.randint(low, high), rng.randint(low, high))


def _image_beats(build: MembershipBuildSet, slots: int) -> list[int]:
    """The LOAD image as beats: 2*slots little-endian words a beat."""
    words = build.image_words()
    per_beat = 2 * slots
    assert len(words) % per_beat == 0
    return [sum(word << (64 * index) for index, word in enumerate(words[start : start + per_beat])) for start in range(0, len(words), per_beat)]


def _drive_config(dut, *, load: bool, mode: MembershipMode) -> None:
    dut.cfg_load.value = int(load)
    dut.cfg_mode.value = int(mode)
    dut.cfg_kind.value = int(MembershipKind.EXACT_BITMAP)


async def _start(dut) -> None:
    cocotb.start_soon(Clock(dut.clk, 10, unit="ns").start(start_high=False))
    dut.rst.value = 1
    _drive_config(dut, load=False, mode=MembershipMode.SEMI)
    dut.input_valid.value = 0
    dut.input_data.value = 0
    dut.input_last.value = 0
    dut.output_ready.value = 0
    dut.status_ready.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _load(dut, build: MembershipBuildSet) -> None:
    """Stream the image and take the success close-out; nothing is forwarded."""
    _drive_config(dut, load=True, mode=MembershipMode.SEMI)
    dut.output_ready.value = 1
    await _send_beats(dut, _image_beats(build, _slots(dut)))
    for _ in range(64):
        await ReadOnly()
        assert int(dut.output_valid.value) == 0, "a load forwarded a beat"
        if int(dut.status_valid.value) == 1:
            break
        await RisingEdge(dut.clk)
    else:
        raise AssertionError("the load never closed out")
    assert int(dut.status_error.value) == 0
    await RisingEdge(dut.clk)
    dut.status_ready.value = 1
    await RisingEdge(dut.clk)
    dut.status_ready.value = 0
    dut.output_ready.value = 0
    assert int(dut.selected_count.value) == 0


async def _probe(dut, rows, build: MembershipBuildSet, mode: MembershipMode, *, ready_pattern=(1,)):
    """One probe batch: every output beat is its input beat with the rows
    the mode drops replaced by pads."""
    slots = _slots(dut)
    input_beats = _beats(rows, slots)
    _drive_config(dut, load=False, mode=mode)
    sender = cocotb.start_soon(_send_beats(dut, input_beats))
    output_beats = await _collect_output(dut, ready_pattern, expect_beats=len(input_beats))
    await sender

    expected = filter_rows_by_membership(rows, build, mode=mode)
    kept = set(expected)
    expected_beats = []
    for beat in input_beats:
        filtered = 0
        for slot in range(slots):
            bits = (beat >> (128 * slot)) & _PAD_ROW
            keep = bits == _PAD_ROW or _decode_row(bits) in kept
            filtered |= (bits if keep else _PAD_ROW) << (128 * slot)
        expected_beats.append(filtered)
    assert output_beats == expected_beats
    decoded = _decode_non_pad_rows(output_beats, slots)
    assert decoded == expected
    assert int(dut.selected_count.value) == len(expected)
    assert all(_row_bits(row) != _PAD_ROW for row in rows)
    return decoded
