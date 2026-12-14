from __future__ import annotations

import json
from fractions import Fraction

import pytest

from dau_core.capability_contract import CapabilityContract, capability_contract
from dau_core.composition import (
    LOAD_PHASE_BINDING,
    CompositionError,
    CoreSpec,
    LaneSpec,
    ScanCompositionSpec,
    canonical_spec_json,
    config_registers,
    estimated_resources,
    lane_result_bytes,
    spec_from_canonical,
    spec_hash,
    stream_shape_mismatches,
    throughput_breakdown,
)
from dau_core.registry import core

_PART = "xc7k325tffg900-2"
_CLOCK_NS = 8.0

_VARIANCE = CoreSpec(core="grid-sampled-variance", config={"cfg_shift": "6'd4", "cfg_last": "32'd15"})
_ASOF = CoreSpec(core="asof-backward", config={"cfg_has_tolerance": "1'b0", "cfg_tolerance": "64'd0"})


def _bars(selectors: tuple[int, ...], *, in_words: int = 4) -> LaneSpec:
    """A gather onto the bar row, the bucket key and the grouped terminal."""
    return LaneSpec(
        cores=(
            CoreSpec(
                core="int32-record-gather",
                params={"IN_WORDS": in_words, "OUT_WORDS": 3},
                config={f"cfg_sel{index}": f"32'h{selector:03x}" for index, selector in enumerate(selectors)},
            ),
            CoreSpec(core="time-bucket-key", config={"cfg_bucket_shift": "6'd4"}),
            CoreSpec(core="grouped-field-aggregation"),
        )
    )


def _tree() -> LaneSpec:
    """Lane input -> {variance, asof -> {bars A, bars B}}."""
    return LaneSpec(
        cores=(),
        branches=(
            LaneSpec(cores=(_VARIANCE,)),
            LaneSpec(cores=(_ASOF,), branches=(_bars((0x001, 0x041, 0x000, 0x040, 0x002, 0x042)), _bars((0x001, 0x003, 0x000, 0x040, 0x041, 0x042)))),
        ),
    )


def _spec(lanes: int = 1, **fields) -> ScanCompositionSpec:
    if lanes > 1:
        fields |= {
            "data_width": 512,
            "front_gearbox": CoreSpec(core="record-gearbox", params={"IN_WIDTH": 512, "RECORD_WORDS": 3}),
            "partitioner": CoreSpec(core="key-mask-dispatcher", params={"RECORD_WORDS": 3, "RECORD_INPUT": 1, "IN_WIDTH": 192}),
        }
    return ScanCompositionSpec(name="tree", lanes=(_tree(),) * lanes, fused_chain=True, **fields)


def test_a_linear_lane_writes_no_branches_into_its_canonical_form() -> None:
    linear = ScanCompositionSpec(name="linear", lanes=(LaneSpec(cores=(_VARIANCE,)),))
    assert "branches" not in canonical_spec_json(linear)
    assert '"branches"' in canonical_spec_json(_spec())


def test_a_branched_spec_round_trips_and_hashes_its_tree() -> None:
    spec = _spec(lanes=4)
    assert spec_from_canonical(canonical_spec_json(spec)) == spec
    # the same cores, split differently, are a different design
    swapped = spec.replace(lanes=(LaneSpec(cores=(), branches=tuple(reversed(_tree().branches))),) * 4)
    assert spec_hash(swapped) != spec_hash(spec)


def test_result_windows_are_lane_major_then_depth_first() -> None:
    windows = _spec(lanes=4).result_windows()
    assert len(windows) == 12
    assert [(window.lane, window.branch) for window in windows[:3]] == [(0, (0,)), (0, (1, 0)), (0, (1, 1))]
    assert [window.index for window in windows] == list(range(12))
    assert [window.lane for window in windows] == [lane for lane in range(4) for _ in range(3)]
    assert [window.sink.core for window in windows[:3]] == ["grid-sampled-variance", "grouped-field-aggregation", "grouped-field-aggregation"]
    assert lane_result_bytes(windows[0]) == lane_result_bytes(LaneSpec(cores=(_VARIANCE,)))
    # a linear design has a window per lane, at the lane's own index
    linear = ScanCompositionSpec(name="linear", lanes=(LaneSpec(cores=(_VARIANCE,)),) * 2)
    assert [(window.index, window.lane, window.branch) for window in linear.result_windows()] == [(0, 0, ()), (1, 1, ())]


def test_lane_views_of_a_tree() -> None:
    lane = _tree()
    assert [sink.core for sink in lane.sinks] == ["grid-sampled-variance", "grouped-field-aggregation", "grouped-field-aggregation"]
    assert lane.heads == (_VARIANCE, _ASOF)
    assert lane.chain == () and lane.partition is None
    assert lane.branches[1].chain == (_ASOF,)
    with pytest.raises(CompositionError, match="read sinks"):
        _ = lane.sink


def test_a_split_places_the_stream_broadcast_even_behind_a_dispatcher() -> None:
    names = _spec(lanes=4).core_names()
    assert "stream-broadcast" in names and "key-mask-dispatcher" in names
    assert {"grid-sampled-variance", "asof-backward", "int32-record-gather", "time-bucket-key", "grouped-field-aggregation"} <= set(names)


def test_pricing_counts_every_branch_a_writer_per_sink_and_a_broadcast_per_split() -> None:
    def lut(name: str, params=None) -> int:
        return core(name).resource_measurement(part=_PART, clock_ns=_CLOCK_NS, params=params or {}).usable_envelope().lut

    # the gathers read the 7-word feature record, the shape they are measured at
    features = LaneSpec(
        cores=(_ASOF, CoreSpec(core="market-feature")),
        branches=(_bars((0x001, 0x041, 0x000, 0x040, 0x003, 0x005), in_words=7), _bars((0x001, 0x005, 0x000, 0x040, 0x041, 0x003), in_words=7)),
    )
    spec = ScanCompositionSpec(name="features", lanes=(LaneSpec(cores=(), branches=(LaneSpec(cores=(_VARIANCE,)), features)),), fused_chain=True)
    assert stream_shape_mismatches(spec) == ()
    tree = estimated_resources(spec, part=_PART, clock_ns=_CLOCK_NS).lut
    shell = sum(lut(name) for name in ("axi-burst-reader", "axi-write-mux", "identity-registers", "stream-broadcast"))
    cores = sum(lut(core_spec.core, dict(core_spec.params)) for core_spec in spec.lanes[0].tree_cores())
    # the scan's broadcast, one per split (two), and a writer per sink (three)
    assert tree == shell + 2 * lut("stream-broadcast") + 3 * lut("axi-record-writer") + cores


def test_a_branched_lane_runs_at_its_slowest_core() -> None:
    breakdown = throughput_breakdown(_spec())
    asof = core("asof-backward").ingest
    assert asof is not None
    assert breakdown.rows_per_cycle == Fraction(asof.rows, asof.per_cycles)
    assert breakdown.binding.core == "asof-backward"
    assert sum(stage.role == "lane terminal" for stage in breakdown.stages) == 3
    with pytest.raises(CompositionError, match="branches"):
        throughput_breakdown(_spec(), stage_pass_fractions={0: [Fraction(1)]})


def test_record_widths_are_checked_into_every_branch() -> None:
    assert stream_shape_mismatches(_spec(lanes=4)) == ()
    narrow = LaneSpec(
        cores=(), branches=(LaneSpec(cores=(_VARIANCE,)), LaneSpec(cores=(_ASOF,), branches=(_bars((1,) * 6), LaneSpec(cores=(_VARIANCE,)))))
    )
    assert stream_shape_mismatches(ScanCompositionSpec(name="narrow", lanes=(narrow,), fused_chain=True)) == (
        "lane 0 branch 1 branch 1 feed: producer 'asof-backward' emits 4-word records, but consumer 'grid-sampled-variance' expects 3-word records",
    )


def test_tree_shapes_the_shell_cannot_place_are_refused() -> None:
    with pytest.raises(CompositionError, match="at least two branches"):
        LaneSpec(cores=(_ASOF,), branches=(LaneSpec(cores=(_VARIANCE,)),))
    with pytest.raises(CompositionError, match="split straight after a split"):
        LaneSpec(cores=(), branches=(LaneSpec(cores=(_VARIANCE,)), LaneSpec(cores=(), branches=(LaneSpec(cores=(_VARIANCE,)),) * 2)))
    partition = CoreSpec(core="pair-key-filter", config={"cfg_key_mask": "32'd1", "cfg_key_match": "32'd0"})
    with pytest.raises(CompositionError, match="only the lane's own trunk"):
        LaneSpec(cores=(), branches=(LaneSpec(cores=(partition, _VARIANCE)), LaneSpec(cores=(_VARIANCE,))))
    # a trunk does take one
    assert LaneSpec(cores=(partition,), branches=(LaneSpec(cores=(_VARIANCE,)),) * 2).partition == partition
    with pytest.raises(CompositionError, match="fused_chain"):
        ScanCompositionSpec(name="unfused", lanes=(_tree(),))
    with pytest.raises(CompositionError, match="cannot hold a branched lane"):
        _spec(reconfigurable=True)
    with pytest.raises(CompositionError, match="LOAD image does not split"):
        loading = CoreSpec(core="membership-filter", params={"KEY_SPACE": 128}, config={"cfg_load": LOAD_PHASE_BINDING})
        ScanCompositionSpec(name="load", lanes=(LaneSpec(cores=(loading,), branches=(LaneSpec(cores=(_VARIANCE,)),) * 2),))
    assert config_registers(_spec()) == ()


def test_the_contract_advertises_windows_per_dispatched_lane() -> None:
    contract = capability_contract(_spec(lanes=4))
    assert contract.lane_count == 12
    assert contract.dispatched_lane_count == 4
    assert [(window.index, window.lane, window.branch, window.sink.core) for window in contract.result_windows[3:6]] == [
        (3, 1, (0,), "grid-sampled-variance"),
        (4, 1, (1, 0), "grouped-field-aggregation"),
        (5, 1, (1, 1), "grouped-field-aggregation"),
    ]
    mapping = contract.to_mapping()
    assert mapping["lane_count"] == 12
    assert mapping["lanes"][0]["cores"] == [] and len(mapping["lanes"][0]["branches"]) == 2
    assert CapabilityContract.from_mapping(json.loads(json.dumps(mapping))) == contract
    linear = capability_contract(ScanCompositionSpec(name="linear", lanes=(LaneSpec(cores=(_VARIANCE,)),)))
    assert "branches" not in linear.to_mapping()["lanes"][0]
    assert linear.lane_count == linear.dispatched_lane_count == 1
