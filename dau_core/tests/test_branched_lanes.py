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

_GROUPS = CoreSpec(core="grouped-field-aggregation")
# a terminal-shaped core mid-lane, so a tree through it is a fused chain
_TOP = CoreSpec(core="streaming-top-k")


def _mapped(op: int) -> LaneSpec:
    """A map stage and the bar terminal."""
    return LaneSpec(cores=(CoreSpec(core="row-map-alu", config={"cfg_op": f"3'd{op}"}), CoreSpec(core="bar-aggregation")))


def _tree() -> LaneSpec:
    """Lane input -> {groups, top-k -> {map A -> bars, map B -> bars}}."""
    return LaneSpec(cores=(), branches=(LaneSpec(cores=(_GROUPS,)), LaneSpec(cores=(_TOP,), branches=(_mapped(1), _mapped(2)))))


def _spec(lanes: int = 1, **fields) -> ScanCompositionSpec:
    if lanes > 1:
        fields |= {"data_width": 512, "partitioner": CoreSpec(core="key-mask-dispatcher", params={"IN_WIDTH": 512})}
    return ScanCompositionSpec(name="tree", lanes=(_tree(),) * lanes, fused_chain=True, **fields)


def test_a_linear_lane_writes_no_branches_into_its_canonical_form() -> None:
    linear = ScanCompositionSpec(name="linear", lanes=(LaneSpec(cores=(_GROUPS,)),))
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
    assert [window.sink.core for window in windows[:3]] == ["grouped-field-aggregation", "bar-aggregation", "bar-aggregation"]
    assert lane_result_bytes(windows[0]) == lane_result_bytes(LaneSpec(cores=(_GROUPS,)))
    # a linear design has a window per lane, at the lane's own index
    linear = ScanCompositionSpec(name="linear", lanes=(LaneSpec(cores=(_GROUPS,)),) * 2)
    assert [(window.index, window.lane, window.branch) for window in linear.result_windows()] == [(0, 0, ()), (1, 1, ())]


def test_lane_views_of_a_tree() -> None:
    lane = _tree()
    assert [sink.core for sink in lane.sinks] == ["grouped-field-aggregation", "bar-aggregation", "bar-aggregation"]
    assert lane.heads == (_GROUPS, _TOP)
    assert lane.chain == () and lane.partition is None
    assert lane.branches[1].chain == (_TOP,)
    with pytest.raises(CompositionError, match="read sinks"):
        _ = lane.sink


def test_a_split_places_the_stream_broadcast_even_behind_a_dispatcher() -> None:
    names = _spec(lanes=4).core_names()
    assert "stream-broadcast" in names and "key-mask-dispatcher" in names
    assert {"grouped-field-aggregation", "streaming-top-k", "row-map-alu", "bar-aggregation"} <= set(names)


def test_pricing_counts_every_branch_a_writer_per_sink_and_a_broadcast_per_split() -> None:
    def lut(name: str, params=None) -> int:
        return core(name).resource_measurement(part=_PART, clock_ns=_CLOCK_NS, params=params or {}).usable_envelope().lut

    spec = _spec()
    assert stream_shape_mismatches(spec) == ()
    tree = estimated_resources(spec, part=_PART, clock_ns=_CLOCK_NS).lut
    shell = sum(lut(name) for name in ("axi-burst-reader", "axi-write-mux", "identity-registers", "stream-broadcast"))
    cores = sum(lut(core_spec.core, dict(core_spec.params)) for core_spec in spec.lanes[0].tree_cores())
    # the scan's broadcast, one per split (two), and a writer per sink (three)
    assert tree == shell + 2 * lut("stream-broadcast") + 3 * lut("axi-record-writer") + cores


def test_a_branched_lane_runs_at_its_slowest_core() -> None:
    breakdown = throughput_breakdown(_spec())
    slowest = core("row-map-alu").ingest
    assert slowest is not None
    assert breakdown.rows_per_cycle == Fraction(slowest.rows, slowest.per_cycles)
    assert breakdown.binding.core == "row-map-alu"
    assert sum(stage.role == "lane terminal" for stage in breakdown.stages) == 3
    with pytest.raises(CompositionError, match="branches"):
        throughput_breakdown(_spec(), stage_pass_fractions={0: [Fraction(1)]})


def test_record_widths_are_checked_into_every_branch() -> None:
    assert stream_shape_mismatches(_spec(lanes=4)) == ()
    wide_groups = LaneSpec(cores=(CoreSpec(core="grouped-field-aggregation", params={"SUM_FIELDS": 1}),))
    narrow = LaneSpec(cores=(), branches=(LaneSpec(cores=(_GROUPS,)), LaneSpec(cores=(_TOP,), branches=(_mapped(1), wide_groups))))
    assert stream_shape_mismatches(ScanCompositionSpec(name="narrow", lanes=(narrow,), fused_chain=True)) == (
        "lane 0 branch 1 branch 1 feed: producer 'streaming-top-k' emits 2-word records, but consumer 'grouped-field-aggregation' expects 3-word records",
    )


def test_tree_shapes_the_shell_cannot_place_are_refused() -> None:
    with pytest.raises(CompositionError, match="at least two branches"):
        LaneSpec(cores=(_TOP,), branches=(LaneSpec(cores=(_GROUPS,)),))
    with pytest.raises(CompositionError, match="split straight after a split"):
        LaneSpec(cores=(), branches=(LaneSpec(cores=(_GROUPS,)), LaneSpec(cores=(), branches=(LaneSpec(cores=(_GROUPS,)),) * 2)))
    partition = CoreSpec(core="pair-key-filter", config={"cfg_key_mask": "32'd1", "cfg_key_match": "32'd0"})
    with pytest.raises(CompositionError, match="only the lane's own trunk"):
        LaneSpec(cores=(), branches=(LaneSpec(cores=(partition, _GROUPS)), LaneSpec(cores=(_GROUPS,))))
    # a trunk does take one
    assert LaneSpec(cores=(partition,), branches=(LaneSpec(cores=(_GROUPS,)),) * 2).partition == partition
    with pytest.raises(CompositionError, match="fused_chain"):
        ScanCompositionSpec(name="unfused", lanes=(_tree(),))
    with pytest.raises(CompositionError, match="cannot hold a branched lane"):
        _spec(reconfigurable=True)
    with pytest.raises(CompositionError, match="LOAD image does not split"):
        loading = CoreSpec(core="membership-filter", params={"KEY_SPACE": 128}, config={"cfg_load": LOAD_PHASE_BINDING})
        ScanCompositionSpec(name="load", lanes=(LaneSpec(cores=(loading,), branches=(LaneSpec(cores=(_GROUPS,)),) * 2),))
    assert config_registers(_spec()) == ()


def test_the_contract_advertises_windows_per_dispatched_lane() -> None:
    contract = capability_contract(_spec(lanes=4))
    assert contract.lane_count == 12
    assert contract.dispatched_lane_count == 4
    assert [(window.index, window.lane, window.branch, window.sink.core) for window in contract.result_windows[3:6]] == [
        (3, 1, (0,), "grouped-field-aggregation"),
        (4, 1, (1, 0), "bar-aggregation"),
        (5, 1, (1, 1), "bar-aggregation"),
    ]
    mapping = contract.to_mapping()
    assert mapping["lane_count"] == 12
    assert mapping["lanes"][0]["cores"] == [] and len(mapping["lanes"][0]["branches"]) == 2
    assert CapabilityContract.from_mapping(json.loads(json.dumps(mapping))) == contract
    linear = capability_contract(ScanCompositionSpec(name="linear", lanes=(LaneSpec(cores=(_GROUPS,)),)))
    assert "branches" not in linear.to_mapping()["lanes"][0]
    assert linear.lane_count == linear.dispatched_lane_count == 1
