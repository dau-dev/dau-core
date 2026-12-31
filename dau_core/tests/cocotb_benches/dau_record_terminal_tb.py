"""Record terminal: records pass through unchanged, are counted, and the
batch closes out.

The values are the identity, so most of what can go wrong is in the
handshakes: a word lost or repeated when the sink stalls, a close-out that
overtakes the batch's last word, a count that carries over from the batch
before. Every run here goes through one monitor that checks those on each
cycle, and every expected value comes from the golden."""

from __future__ import annotations

import os
import random
from dataclasses import dataclass, field

import cocotb
from cocotb.clock import Clock
from cocotb.triggers import ReadOnly, RisingEdge

from dau_core.operators import RecordTerminalErrorCode, terminate_records
from dau_core.registry import core
from dau_core.tests.cocotb_benches.rate_probe import assert_sustained_ingest

_CORE = "record-terminal"
_DEFAULT_RECORD_WORDS = core(_CORE).parameters["RECORD_WORDS"].default
# matches the DUT parameter: the runner sets both from one pytest parameter
_RECORD_WORDS = int(os.environ.get("DAU_RECORD_TERMINAL_WORDS", _DEFAULT_RECORD_WORDS))


@dataclass
class _Batch:
    """What the core put on its output and status channels for one batch."""

    words: list[int] = field(default_factory=list)
    lasts: list[bool] = field(default_factory=list)
    error: bool = False
    code: int = 0
    count: int = 0


def _always() -> int:
    return 1


def _cycle(pattern):
    """A ready signal that repeats ``pattern``, one entry a cycle."""
    state = {"tick": 0}

    def ready() -> int:
        state["tick"] += 1
        return pattern[(state["tick"] - 1) % len(pattern)]

    return ready


def _coin(rng: random.Random, high: float):
    return lambda: int(rng.random() < high)


def _records(rng: random.Random, count: int) -> list[int]:
    """The words of ``count`` whole records."""
    return _words(rng, count * _RECORD_WORDS)


def _words(rng: random.Random, count: int) -> list[int]:
    # mostly distinct words, so a swap or a repeat shows, with the edge
    # patterns among them
    return [rng.choice((0, (1 << 64) - 1, 1 << 63)) if rng.random() < 0.1 else rng.randrange(1 << 64) for _ in range(count)]


@cocotb.test()
async def records_are_forwarded_unchanged_and_counted(dut):
    await _start(dut)
    rng = random.Random(20261201)
    for record_count in (1, 2, 37):
        words = _records(rng, record_count)
        (batch,), _ = await _run(dut, [words])
        _assert_golden(batch, words)
        # the count holds after the close-out, and nothing else follows it
        await _assert_quiescent(dut)
        assert int(dut.record_count.value) == batch.count


@cocotb.test()
async def a_stalled_output_beat_holds(dut):
    """The monitor fails a beat that drops or changes while output_ready is
    low; these patterns stall the output register, the slot behind it, and
    both."""
    await _start(dut)
    rng = random.Random(20261202)
    for pattern in ((1, 0), (0, 0, 1), (1, 1, 0, 0, 0), (0, 0, 0, 0, 0, 0, 1)):
        for gap in (0, 1, 3):
            words = _records(rng, 9)
            (batch,), _ = await _run(dut, [words], output_ready=_cycle(pattern), gap=lambda gap=gap: gap)
            _assert_golden(batch, words)


@cocotb.test()
async def the_close_out_holds_until_accepted(dut):
    """A stalled status stays asserted and stable, and the next batch's
    first word waits behind it (the monitor fails an accept while a
    close-out is pending)."""
    await _start(dut)
    rng = random.Random(20261203)
    batches = [_records(rng, 3), _records(rng, 5)]
    observed, _ = await _run(dut, batches, status_ready=_cycle((0, 0, 0, 0, 0, 1)))
    for batch, words in zip(observed, batches, strict=True):
        _assert_golden(batch, words)


@cocotb.test()
async def reset_abandons_the_batch_in_flight(dut):
    await _start(dut)
    rng = random.Random(20261204)
    # a stalled sink takes two words, one in the output register and one
    # behind it, then stops the input: both slots are full and, where a
    # record has more than one word, the batch is inside a record
    dut.output_ready.value = 0
    dut.input_valid.value = 1
    dut.input_last.value = 0
    for word in _words(rng, 2):
        dut.input_data.value = word
        await ReadOnly()
        assert int(dut.input_ready.value) == 1
        await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.input_ready.value) == 0, "a third word accepted with both slots full"
    assert int(dut.output_valid.value) == 1
    await RisingEdge(dut.clk)
    dut.input_valid.value = 0
    dut.rst.value = 1
    await RisingEdge(dut.clk)
    dut.rst.value = 0
    await RisingEdge(dut.clk)
    await ReadOnly()
    assert int(dut.input_ready.value) == 1
    assert int(dut.record_count.value) == 0
    await RisingEdge(dut.clk)
    await _assert_quiescent(dut)
    # nothing of the abandoned batch is left: not its words, not its count,
    # not its place inside a record
    words = _records(rng, 6)
    (batch,), _ = await _run(dut, [words])
    _assert_golden(batch, words)


@cocotb.test()
async def back_to_back_batches_each_close_out(dut):
    """The next batch's first word is offered the cycle after a batch's
    last. Each batch gets its own close-out and its own count."""
    await _start(dut)
    rng = random.Random(20261205)
    batches = [_records(rng, count) for count in (4, 1, 1, 9, 2)]
    observed, _ = await _run(dut, batches)
    for batch, words in zip(observed, batches, strict=True):
        _assert_golden(batch, words)


@cocotb.test(skip=_RECORD_WORDS == 1)
async def a_torn_record_reports_stream_error(dut):
    """A one-word record cannot be torn, so this needs a wider one."""
    await _start(dut)
    rng = random.Random(20261206)
    for whole in (0, 3):
        for tail in sorted({1, _RECORD_WORDS - 1}):
            torn = _words(rng, whole * _RECORD_WORDS + tail)
            assert terminate_records(torn, record_words=_RECORD_WORDS)[2] is RecordTerminalErrorCode.STREAM
            # the batch after a torn one starts on a record boundary again
            good = _records(rng, 2)
            observed, _ = await _run(dut, [torn, good], output_ready=_cycle((1, 0, 1)))
            _assert_golden(observed[0], torn)
            _assert_golden(observed[1], good)


@cocotb.test()
async def random_delays_on_every_channel_do_not_change_a_batch(dut):
    await _start(dut)
    rng = random.Random(20261207)
    batches = [_records(rng, rng.randint(1, 12)) for _ in range(6)]
    if _RECORD_WORDS > 1:
        batches.insert(3, _words(rng, 2 * _RECORD_WORDS + 1))  # a torn one among them
    baseline, _ = await _run(dut, batches)
    for batch, words in zip(baseline, batches, strict=True):
        _assert_golden(batch, words)
    for seed in range(1, 9):
        delays = random.Random(seed)
        observed, _ = await _run(
            dut,
            batches,
            output_ready=_coin(delays, 0.5),
            status_ready=_coin(delays, 0.4),
            gap=lambda delays=delays: delays.choice((0, 0, 0, 1, 2, 5)),
        )
        assert observed == baseline, f"delay seed {seed} changed what the core emitted"


@cocotb.test()
async def sustains_one_word_per_cycle(dut):
    """With the sink ready and the input never idle, every cycle accepts a
    word: a record costs RECORD_WORDS cycles and no more."""
    await _start(dut)
    rng = random.Random(20261208)
    record_count = 256
    words = _records(rng, record_count)
    (batch,), cycles = await _run(dut, [words])
    _assert_golden(batch, words)
    dut._log.info(
        "RATE %s RECORD_WORDS=%d records=%d words=%d cycles=%d cycles/record=%.3f",
        _CORE,
        _RECORD_WORDS,
        record_count,
        len(words),
        cycles,
        cycles / record_count,
    )
    assert cycles == len(words), f"{len(words)} words took {cycles} cycles to accept"


@cocotb.test(skip=_RECORD_WORDS != _DEFAULT_RECORD_WORDS)
async def sustains_the_declared_ingest(dut):
    """The registry declares the rate at the default record width, so that
    is the width the declaration is checked at."""
    await _start(dut)
    words = _records(random.Random(20261209), 512)
    await assert_sustained_ingest(dut, _CORE, send=lambda: _send(dut, [words]), input_beats=len(words), beats_per_row=_RECORD_WORDS)


def _assert_golden(batch: _Batch, words: list[int]) -> None:
    records, count, error = terminate_records(words, record_words=_RECORD_WORDS)
    assert batch.words == [word for record in records for word in record], "forwarded words differ from the golden's"
    assert batch.lasts == [False] * (len(batch.words) - 1) + [True], "output_last did not ride the batch's last word alone"
    assert batch.error == (error is not RecordTerminalErrorCode.OK)
    assert batch.code == error, f"status code {batch.code} != {error!r}"
    assert batch.count == count, f"record_count {batch.count} != {count}"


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


async def _send(dut, batches, *, gap=None) -> None:
    """Offer every word of every batch, input_last on each batch's last,
    with ``gap()`` idle cycles before each word."""
    for words in batches:
        for index, word in enumerate(words):
            for _ in range(gap() if gap is not None else 0):
                dut.input_valid.value = 0
                await RisingEdge(dut.clk)
            dut.input_data.value = word
            dut.input_last.value = int(index == len(words) - 1)
            dut.input_valid.value = 1
            while True:
                await ReadOnly()
                fired = int(dut.input_ready.value) == 1
                await RisingEdge(dut.clk)
                if fired:
                    break
    dut.input_valid.value = 0
    dut.input_last.value = 0


async def _run(dut, batches, *, output_ready=_always, status_ready=_always, gap=None) -> tuple[list[_Batch], int]:
    """Send ``batches`` and collect what the core emits for each, checking
    the handshakes on every cycle. Also returns the cycles from the first
    accepted word to the last."""
    send = cocotb.start_soon(_send(dut, batches, gap=gap))
    observed: list[_Batch] = []
    batch = _Batch()
    stalled_output = None
    stalled_status = None
    accepts: list[int] = []
    for tick in range(4096 + 64 * sum(len(words) for words in batches)):
        dut.output_ready.value = output_ready()
        dut.status_ready.value = status_ready()
        await ReadOnly()
        output = (int(dut.output_data.value), bool(int(dut.output_last.value))) if int(dut.output_valid.value) else None
        status = (
            (bool(int(dut.status_error.value)), int(dut.status_error_code.value), int(dut.record_count.value))
            if int(dut.status_valid.value)
            else None
        )
        if stalled_output is not None:
            assert output == stalled_output, f"a stalled output beat changed: {stalled_output} -> {output}"
        if stalled_status is not None:
            assert status == stalled_status, f"a stalled close-out changed: {stalled_status} -> {status}"
        if int(dut.input_valid.value) and int(dut.input_ready.value):
            assert status is None, "a word was accepted while a close-out was pending"
            accepts.append(tick)
        if output is not None and int(dut.output_ready.value):
            assert not (batch.lasts and batch.lasts[-1]), "a word left after the batch's last and before its close-out"
            batch.words.append(output[0])
            batch.lasts.append(output[1])
        stalled_output = output if output is not None and not int(dut.output_ready.value) else None
        if status is not None and int(dut.status_ready.value):
            assert batch.lasts and batch.lasts[-1], "the close-out overtook the batch's last word"
            batch.error, batch.code, batch.count = status
            observed.append(batch)
            batch = _Batch()
        stalled_status = status if status is not None and not int(dut.status_ready.value) else None
        await RisingEdge(dut.clk)
        if len(observed) == len(batches):
            break
    else:
        raise AssertionError(f"{len(observed)} of {len(batches)} batches closed out")
    await send
    dut.output_ready.value = 0
    dut.status_ready.value = 0
    return observed, accepts[-1] - accepts[0] + 1


async def _assert_quiescent(dut) -> None:
    dut.output_ready.value = 1
    dut.status_ready.value = 1
    for _ in range(6):
        await ReadOnly()
        assert int(dut.output_valid.value) == 0, "output beat after batch completion"
        assert int(dut.status_valid.value) == 0, "status beat after batch completion"
        await RisingEdge(dut.clk)
    dut.output_ready.value = 0
    dut.status_ready.value = 0
