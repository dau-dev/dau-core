"""The record terminal's golden: the identity on a batch of records, the
count of whole ones, and the torn-record code."""

from __future__ import annotations

import random

import pytest

from dau_core.operators import DedupErrorCode, FilterErrorCode, RecordTerminalErrorCode, gearbox_records, terminate_records

_MASK64 = (1 << 64) - 1
_RECORD_WORDS = (1, 2, 3, 4, 7, 16)


def _words(rng: random.Random, count: int) -> list[int]:
    return [rng.randrange(1 << 64) for _ in range(count)]


@pytest.mark.parametrize("record_words", _RECORD_WORDS)
def test_whole_records_come_back_unchanged_and_counted(record_words: int) -> None:
    rng = random.Random(record_words)
    for record_count in (1, 2, 5, 64):
        words = _words(rng, record_count * record_words)
        records, count, error = terminate_records(words, record_words=record_words)
        assert [word for record in records for word in record] == words
        assert all(len(record) == record_words for record in records)
        assert (count, error) == (record_count, RecordTerminalErrorCode.OK)


@pytest.mark.parametrize("record_words", _RECORD_WORDS)
def test_it_agrees_with_the_gearbox_on_the_record_sequence(record_words: int) -> None:
    """Both are the identity on a stream of back-to-back records, so on a
    whole batch they cut the same records."""
    words = _words(random.Random(100 + record_words), 9 * record_words)
    records, count, _ = terminate_records(words, record_words=record_words)
    assert records == gearbox_records(words, record_words=record_words, record_count=count)


@pytest.mark.parametrize("record_words", [width for width in _RECORD_WORDS if width > 1])
def test_a_batch_ending_inside_a_record_is_torn(record_words: int) -> None:
    rng = random.Random(200 + record_words)
    for whole in (0, 1, 6):
        for tail in range(1, record_words):
            words = _words(rng, whole * record_words + tail)
            records, count, error = terminate_records(words, record_words=record_words)
            # every word is forwarded before the core can tell
            assert [word for record in records for word in record] == words
            assert [len(record) for record in records] == [record_words] * whole + [tail]
            assert (count, error) == (0, RecordTerminalErrorCode.STREAM)


def test_a_one_word_record_cannot_be_torn() -> None:
    rng = random.Random(7)
    for length in range(1, 20):
        assert terminate_records(_words(rng, length), record_words=1)[1:] == (length, RecordTerminalErrorCode.OK)


def test_batches_of_one_scan_sum_to_the_scan() -> None:
    """A scan cut into batches at record boundaries forwards the same
    records, and the batch counts add up to the scan's."""
    rng = random.Random(11)
    record_words = 3
    words = _words(rng, 40 * record_words)
    whole, total, _ = terminate_records(words, record_words=record_words)
    for _ in range(20):
        cut = rng.randrange(1, 40) * record_words
        first, first_count, _ = terminate_records(words[:cut], record_words=record_words)
        second, second_count, _ = terminate_records(words[cut:], record_words=record_words)
        assert first + second == whole
        assert first_count + second_count == total


def test_a_word_is_its_64_bit_pattern() -> None:
    signed, _, _ = terminate_records([-1, -(1 << 63), 5], record_words=3)
    unsigned, _, _ = terminate_records([_MASK64, 1 << 63, 5 + (1 << 64)], record_words=3)
    assert signed == unsigned == [(_MASK64, 1 << 63, 5)]


def test_the_torn_record_code_is_the_palettes() -> None:
    assert RecordTerminalErrorCode.STREAM == FilterErrorCode.STREAM == DedupErrorCode.STREAM == 2
    assert RecordTerminalErrorCode.OK == 0


def test_a_batch_of_no_words_is_not_a_batch() -> None:
    with pytest.raises(ValueError, match="at least one word"):
        terminate_records([], record_words=2)
    with pytest.raises(ValueError, match="record_words must be positive"):
        terminate_records([1], record_words=0)
