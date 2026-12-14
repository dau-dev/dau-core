from __future__ import annotations

import random

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.temporal import GridVariance, GridVarianceErrorCode, grid_sampled_variance
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest

BUILD, PROBE = 0, 1
INT32_MIN, INT32_MAX = -(1 << 31), (1 << 31) - 1

# shift 2 (step 4), last 5: grid 0, 4, 8, 12, 16, 20. (rec_type, key, time, a, b)
_SHIFT, _LAST = 2, 5
_RECORDS = [
    (BUILD, 1, 0, 10, 10),  # on g0
    (BUILD, 1, 4, 15, 15),  # on g4: counts for g4
    (PROBE, 1, 6, 999, 999),  # skipped
    (BUILD, 1, 13, 50, 50),  # g8 and g12 carry 30; g16 takes 100
    (BUILD, 1, 30, 500, 500),  # past g_last: moves nothing
    (PROBE, 2, 1, 1, 1),
    (BUILD, 2, 9, 3, 4),  # one build: g12..g20 defined, two unchanged steps
    (PROBE, 3, 2, 5, 5),  # probes only: an empty record
    (PROBE, 3, 7, 5, 5),
    (BUILD, 4, 21, 8, 8),  # first build past g_last: nothing defined
    (BUILD, 5, -3, 1, 1),  # before g0, superseded on g0
    (BUILD, 5, 0, 3, 3),
    (BUILD, 5, 1, 5, 5),
    (BUILD, -7, 8, INT32_MIN, INT32_MIN),  # negative key, full-range payloads
    (BUILD, -7, 12, INT32_MIN, 852_516_352),  # a 3e9 step: its square just fits INT64
]


@cocotb.test()
async def grid_variance_matches_golden(dut):
    await _start(dut)
    expected = grid_sampled_variance(_RECORDS, shift=_SHIFT, last=_LAST)
    assert expected[0][0] == GridVariance(key=1, total=10**2 + 70**2, count=5)
    assert await _run(dut, _RECORDS, shift=_SHIFT, last=_LAST) == expected


@cocotb.test()
async def grid_variance_reappearing_key_is_a_new_record(dut):
    await _start(dut)
    records = [(BUILD, 3, 0, 1, 1), (BUILD, 3, 8, 4, 4), (BUILD, 4, 0, 9, 9), (BUILD, 3, 4, 7, 7)]
    expected = grid_sampled_variance(records, shift=2, last=3)
    assert [record.key for record in expected[0]] == [3, 4, 3]
    assert await _run(dut, records, shift=2, last=3) == expected


@cocotb.test()
async def grid_variance_single_grid_point_has_no_steps(dut):
    await _start(dut)
    records = [(BUILD, 1, 0, 5, 5), (BUILD, 1, 3, 9, 9), (BUILD, 2, -1, 1, 2)]
    expected = grid_sampled_variance(records, shift=0, last=0)
    assert expected == ([GridVariance(1, 0, 0), GridVariance(2, 0, 0)], GridVarianceErrorCode.OK)
    assert await _run(dut, records, shift=0, last=0) == expected


@cocotb.test()
async def grid_variance_int64_time_axis(dut):
    await _start(dut)
    # extreme times: INT64_MIN before g0, a step of 2**40, a build at INT64_MAX
    int64_min, int64_max = -(1 << 63), (1 << 63) - 1
    records = [
        (BUILD, 1, int64_min, 1, 0),
        (BUILD, 1, (1 << 40) + 1, 2, 0),
        (BUILD, 1, 3 << 40, 6, 0),
        (BUILD, 1, int64_max, 100, 0),
    ]
    for last in (2, 3, 0xFFFF_FFFF >> 4):
        expected = grid_sampled_variance(records, shift=40, last=last) if last < 64 else None
        rows = await _run(dut, records, shift=40, last=last)
        if expected is not None:
            assert rows == expected
        else:
            # too many points for the golden's literal walk: the carry is closed form
            assert rows == ([GridVariance(1, 1 + 16 + 94**2, last)], GridVarianceErrorCode.OK)


@cocotb.test()
async def grid_variance_random_streams_match_golden(dut):
    await _start(dut)
    rng = random.Random(20261214)
    for _ in range(40):
        shift = rng.randint(0, 4)
        last = rng.randint(0, 24)
        records = _random_records(rng, shift=shift, last=last, magnitude=1 << 20)
        assert await _run(dut, records, shift=shift, last=last) == grid_sampled_variance(records, shift=shift, last=last)


@cocotb.test()
async def grid_variance_random_backpressure_and_gaps(dut):
    await _start(dut)
    rng = random.Random(7)
    for _ in range(12):
        shift = rng.randint(0, 3)
        last = rng.randint(1, 16)
        records = _random_records(rng, shift=shift, last=last, magnitude=1 << 16)
        ready = tuple(rng.randint(0, 1) for _ in range(rng.randint(2, 9))) + (1,)
        valid = tuple(rng.randint(0, 1) for _ in range(rng.randint(2, 7))) + (1,)
        rows = await _run(dut, records, shift=shift, last=last, ready_pattern=ready, valid_pattern=valid)
        assert rows == grid_sampled_variance(records, shift=shift, last=last)


@cocotb.test()
async def grid_variance_full_range_payloads_overflow_or_match(dut):
    await _start(dut)
    # full-range int32 payloads: steps reach 2**33, so some keys leave INT64
    # and some do not; the core and the golden must agree on which
    rng = random.Random(11)
    outcomes = set()
    for _ in range(24):
        last = rng.randint(1, 6)
        records = _random_records(rng, shift=1, last=last, magnitude=1 << 31, keys=rng.randint(1, 3))
        expected = grid_sampled_variance(records, shift=1, last=last)
        assert await _run(dut, records, shift=1, last=last) == expected
        outcomes.add(expected[1])
    assert outcomes == {GridVarianceErrorCode.OK, GridVarianceErrorCode.RANGE}


@cocotb.test()
async def grid_variance_overflow_is_range_error_then_rearms(dut):
    await _start(dut)
    # one square past INT64: a step of 2**33 - 2
    single = [(BUILD, 1, 0, INT32_MIN, INT32_MIN), (BUILD, 1, 1, INT32_MAX, INT32_MAX)]
    # each square fits, their sum does not
    big = 3_000_000_000  # big**2 < 2**63 < 2 * big**2
    summed = [(BUILD, 1, 0, 0, 0), (BUILD, 1, 1, big // 2, big - big // 2), (BUILD, 1, 2, 0, 0)]
    # an earlier key is fine, the overflowing key is not, later keys still drain
    mixed = [(BUILD, 0, 0, 1, 1), (BUILD, 0, 1, 2, 2), *summed, (BUILD, 2, 0, 3, 3), (BUILD, 2, 5, 4, 4)]
    for records in (single, summed, mixed):
        assert grid_sampled_variance(records, shift=0, last=3) == ([], GridVarianceErrorCode.RANGE)
        assert await _run(dut, records, shift=0, last=3) == ([], GridVarianceErrorCode.RANGE)
    # the batch after an error is clean
    assert await _run(dut, _RECORDS, shift=_SHIFT, last=_LAST) == grid_sampled_variance(_RECORDS, shift=_SHIFT, last=_LAST)


@cocotb.test()
async def grid_variance_torn_record_is_stream_error(dut):
    await _start(dut)
    for torn_at in (0, 1, 4):  # input_last on w0, w1, and the second record's w1
        words = _words([(BUILD, 1, 0, 1, 1), (BUILD, 1, 4, 2, 2)])[: torn_at + 1]
        await _send_words(dut, words)
        words_out, _ = await _collect(dut, (1,))
        assert words_out == []
        assert await _accept_status(dut) == (GridVarianceErrorCode.STREAM, 0)
    assert await _run(dut, _RECORDS, shift=_SHIFT, last=_LAST) == grid_sampled_variance(_RECORDS, shift=_SHIFT, last=_LAST)


@cocotb.test()
async def sustained_ingest_meets_registry_floor(dut):
    await _start(dut)
    # one key per record: every record also closes a key, the queue's worst case
    records = [(int(index % 3 == 0), index, index * 3, index, -index) for index in range(256)]
    dut.cfg_shift.value = 1
    dut.cfg_last.value = 64
    await assert_sustained_ingest(
        dut,
        "grid-sampled-variance",
        send=lambda: _send_words(dut, _words(records)),
        input_beats=3 * len(records),
        beats_per_row=3,
    )


def _random_records(rng, *, shift, last, magnitude, keys=None):
    step = 1 << shift
    records = []
    for key in sorted(rng.sample(range(-40, 40), keys or rng.randint(1, 6))):
        times = []
        for _ in range(rng.randint(1, 10)):
            pick = rng.random()
            if pick < 0.4:
                times.append(rng.randint(0, last + 1) * step)  # exactly on a grid point
            elif pick < 0.5:
                times.append(rng.randint(-3 * step, -1))  # before g0
            elif pick < 0.6:
                times.append((last + rng.randint(1, 3)) * step + rng.randint(0, step))  # past g_last
            else:
                times.append(rng.randint(0, (last + 1) * step))
        for time in sorted(times):
            rec_type = PROBE if rng.random() < 0.3 else BUILD
            a = rng.randint(-magnitude, magnitude - 1)
            b = rng.randint(-magnitude, magnitude - 1)
            records.append((rec_type, key, time, a, b))
    return records


async def _start(dut) -> None:
    clock = Clock(dut.clk, 10, unit="ns")
    cocotb.start_soon(clock.start(start_high=False))
    dut.rst.value = 1
    dut.input_valid.value = 0
    dut.input_data.value = 0
    dut.input_last.value = 0
    dut.output_ready.value = 0
    dut.status_ready.value = 0
    dut.cfg_shift.value = 0
    dut.cfg_last.value = 0
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)


async def _run(dut, records, *, shift, last, ready_pattern=(1,), valid_pattern=(1,)):
    dut.cfg_shift.value = shift
    dut.cfg_last.value = last
    send = cocotb.start_soon(_send_words(dut, _words(records), valid_pattern))
    words, last_at = await _collect(dut, ready_pattern)
    await send
    code, count = await _accept_status(dut)
    if code != GridVarianceErrorCode.OK:
        return [], code
    assert len(words) % 2 == 0, "key records are 2 words"
    assert last_at == len(words) - 1, (last_at, len(words))  # output_last on the final beat only
    assert count == len(words) // 2
    rows = []
    for offset in range(0, len(words), 2):
        head, total = words[offset], words[offset + 1]
        rows.append(GridVariance(key=_signed32(head & 0xFFFFFFFF), total=total, count=head >> 32))
    return rows, code


def _words(records):
    words = []
    for rec_type, key, time, a, b in records:
        words.append(((rec_type & 0xFFFFFFFF) << 32) | (key & 0xFFFFFFFF))
        words.append(time & ((1 << 64) - 1))
        words.append(((b & 0xFFFFFFFF) << 32) | (a & 0xFFFFFFFF))
    return words


async def _send_words(dut, words, valid_pattern=(1,)) -> None:
    tick = 0
    for index, word in enumerate(words):
        while not valid_pattern[tick % len(valid_pattern)]:
            dut.input_valid.value = 0
            tick += 1
            await RisingEdge(dut.clk)
        dut.input_data.value = word
        dut.input_last.value = int(index == len(words) - 1)
        dut.input_valid.value = 1
        while True:
            await ReadOnly()
            fired = int(dut.input_ready.value) == 1
            await RisingEdge(dut.clk)
            tick += 1
            if fired:
                break
    dut.input_valid.value = 0
    dut.input_last.value = 0


async def _collect(dut, ready_pattern):
    # the close-out follows the last output beat, so collect until status
    words = []
    last_at = None
    for tick in range(1 << 16):
        ready = ready_pattern[tick % len(ready_pattern)]
        dut.output_ready.value = ready
        await ReadOnly()
        fired = ready == 1 and int(dut.output_valid.value) == 1
        word = int(dut.output_data.value)
        last = int(dut.output_last.value)
        status_pending = int(dut.status_valid.value) == 1
        await RisingEdge(dut.clk)
        if fired:
            words.append(word)
            if last:
                assert last_at is None, "output_last raised twice"
                last_at = len(words) - 1
        if status_pending:
            dut.output_ready.value = 0
            return words, last_at
    raise AssertionError("timed out collecting grid-variance output")


async def _accept_status(dut):
    dut.status_ready.value = 1
    for _ in range(64):
        await ReadOnly()
        if int(dut.status_valid.value) == 1:
            code = int(dut.status_error_code.value)
            assert int(dut.status_error.value) == int(code != 0)
            count = int(dut.record_count.value)
            await RisingEdge(dut.clk)
            dut.status_ready.value = 0
            return GridVarianceErrorCode(code), count
        await RisingEdge(dut.clk)
    raise AssertionError("timed out waiting for status")


def _signed32(value: int) -> int:
    return value - (1 << 32) if value >= 1 << 31 else value
