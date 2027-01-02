from __future__ import annotations

from typing import Any

import pytest

from dau_core.composition import CompositionError, CoreSpec, LaneSpec, ScanCompositionSpec, estimated_resources, stream_shape_mismatches
from dau_core.registry import core

_BAR = CoreSpec(core="bar-aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"})

# Pricing a measured core names a board and a clock. These tests price at one
# coordinate every migrated core carries a met point for; the Artix at 8 ns is
# deliberately NOT it, because two map-ALU cores violate there and refusing to
# price them is the behaviour under test elsewhere.
_PART = "xc7k325tffg900-2"
_CLOCK_NS = 8.0


def _priced(spec: ScanCompositionSpec):
    return estimated_resources(spec, part=_PART, clock_ns=_CLOCK_NS)


def _core_lut(name: str) -> int:
    """A core's LUTs at the coordinate above."""
    return core(name).resource_measurement(part=_PART, clock_ns=_CLOCK_NS, params={}).usable_envelope().lut


def _partition(lane: int, lanes: int) -> CoreSpec:
    return CoreSpec(core="pair-key-filter", config={"cfg_key_mask": f"32'd{lanes - 1}", "cfg_key_match": f"32'd{lane}"})


def bar_noc_spec(lanes: int = 4) -> ScanCompositionSpec:
    return ScanCompositionSpec(
        name=f"bar-noc-{lanes}",
        lanes=tuple(
            LaneSpec(
                cores=(
                    _partition(lane, lanes),
                    _BAR,
                )
            )
            for lane in range(lanes)
        ),
    )


def test_spec_validates_lane_cores() -> None:
    with pytest.raises(CompositionError, match="at least one lane"):
        ScanCompositionSpec(name="empty", lanes=())
    with pytest.raises(CompositionError, match="not an operator"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="stream-broadcast"),)),))
    with pytest.raises(CompositionError, match="status counter"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="int32-map-alu"),)),))


def test_core_names_cover_infrastructure_and_lanes() -> None:
    names = bar_noc_spec().core_names()
    assert "axi-burst-reader" in names and "axi-write-mux" in names
    assert "pair-key-filter" in names and "bar-aggregation" in names
    assert len(names) == len(set(names))


def test_estimated_resources_scale_with_lanes() -> None:
    one = _priced(bar_noc_spec(lanes=1))
    four = _priced(bar_noc_spec(lanes=4))
    per_lane = _core_lut("axi-record-writer") + _core_lut("pair-key-filter") + _core_lut("bar-aggregation")
    assert four.lut - one.lut == 3 * per_lane


def test_single_lane_filterless_scan_is_valid() -> None:
    spec = ScanCompositionSpec(name="bar-scan", lanes=(LaneSpec(cores=(_BAR,)),))
    assert "pair-key-filter" not in spec.core_names()
    assert _priced(spec).lut > 0


def _range_partitioner(lanes: int) -> CoreSpec:
    splitters = ", ".join(f"32'd{10 * (index + 1)}" for index in range(lanes - 1))
    return CoreSpec(core="range-partitioner", config={"cfg_splitters": f"{{{splitters}}}"})


def sorted_scan_spec(lanes: int = 4) -> ScanCompositionSpec:
    return ScanCompositionSpec(
        name=f"sorted-scan-{lanes}",
        lanes=tuple(LaneSpec(cores=(CoreSpec(core="bitonic-sorter"),)) for _ in range(lanes)),
        partitioner=_range_partitioner(lanes),
    )


def test_shared_partitioner_replaces_broadcast() -> None:
    spec = sorted_scan_spec()
    names = spec.core_names()
    assert "range-partitioner" in names
    assert "stream-broadcast" not in names
    assert "bitonic-sorter" in names


def test_shared_partitioner_rejects_per_lane_partitions() -> None:
    with pytest.raises(CompositionError, match="already has a shared partitioner"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        _partition(0, 4),
                        _BAR,
                    )
                ),
            ),
            partitioner=_range_partitioner(4),
        )


def test_shared_partitioner_must_be_operator() -> None:
    with pytest.raises(CompositionError, match="not an operator"):
        ScanCompositionSpec(
            name="bad",
            lanes=(LaneSpec(cores=(_BAR,)),),
            partitioner=CoreSpec(core="stream-broadcast"),
        )


def test_sorted_scan_resources_use_partitioner_envelope() -> None:
    spec = sorted_scan_spec()
    envelope = _priced(spec)
    partitioner = core("range-partitioner").resources
    broadcast = core("stream-broadcast").resources
    assert partitioner is not None and broadcast is not None
    # the partitioner, not the broadcast, is in the sum
    without = _priced(bar_noc_spec())
    assert envelope.lut != without.lut


def q6_scan_spec(lanes: int = 4) -> ScanCompositionSpec:
    """The q6 filter+reduce lane: key-partitioned fan-out, a chain of two
    row-predicate filters (the four-comparison WHERE split across two
    3-term cores) and the revenue map, closed by the field-sum core."""
    where_a = CoreSpec(core="row-predicate-filter", config={"cfg_op0": "3'd1", "cfg_constant0": "32'd568"})
    where_b = CoreSpec(core="row-predicate-filter", config={"cfg_op0": "3'd6", "cfg_constant0": "32'd5"})
    revenue = CoreSpec(core="row-map-alu", config={"cfg_op": "3'd4", "cfg_shift": "5'd15"})
    reduce_core = CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"})
    return ScanCompositionSpec(
        name=f"q6-scan-{lanes}",
        lanes=tuple(
            LaneSpec(
                cores=(
                    _partition(lane, lanes),
                    where_a,
                    where_b,
                    revenue,
                    reduce_core,
                )
            )
            for lane in range(lanes)
        ),
    )


def test_chain_lanes_validate_and_close_core_names() -> None:
    spec = q6_scan_spec()
    names = spec.core_names()
    assert "row-predicate-filter" in names
    assert "row-map-alu" in names
    assert "field-sum-aggregation" in names
    assert len(names) == len(set(names))


def test_chain_stages_must_be_operators() -> None:
    with pytest.raises(CompositionError, match="chain stage 'stream-broadcast' is stream-infra"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="stream-broadcast"),
                        _BAR,
                    )
                ),
            ),
        )


def test_chain_stages_need_no_status_counter() -> None:
    # row-map-alu exposes no count port: legal mid-chain, illegal terminal
    spec = ScanCompositionSpec(
        name="ok",
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="row-map-alu"),
                    _BAR,
                )
            ),
        ),
    )
    assert "row-map-alu" in spec.core_names()
    with pytest.raises(CompositionError, match="status counter"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="row-map-alu"),)),))


def test_a_lane_of_silent_row_stages_ends_in_the_record_terminal() -> None:
    # the row filter is silent on success, so it cannot end a lane; the
    # record terminal behind it counts what it forwards and closes out
    stage = CoreSpec(core="row-predicate-filter")
    with pytest.raises(CompositionError, match="silent on success"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(stage,)),))
    terminal = CoreSpec(core="record-terminal", params={"RECORD_WORDS": 2})
    spec = ScanCompositionSpec(name="filtered-rows", lanes=(LaneSpec(cores=(stage, terminal)),))
    assert spec.lanes[0].sinks == (terminal,)
    assert stream_shape_mismatches(spec) == ()
    # at its default the terminal carries one-word records, not the filter's rows
    narrow = ScanCompositionSpec(name="narrow", lanes=(LaneSpec(cores=(stage, CoreSpec(core="record-terminal"))),))
    assert stream_shape_mismatches(narrow) == (
        "lane 0: producer 'row-predicate-filter' emits 2-word records, but consumer 'record-terminal' expects 1-word records",
    )


def test_chain_resources_are_counted_per_lane() -> None:
    plain = _priced(bar_noc_spec(lanes=2))
    chained = _priced(
        ScanCompositionSpec(
            name="chained",
            lanes=tuple(
                LaneSpec(
                    cores=(
                        _partition(lane, 2),
                        CoreSpec(core="row-map-alu"),
                        _BAR,
                    )
                )
                for lane in range(2)
            ),
        )
    )
    stage = core("row-map-alu").resource_measurement(part=_PART, clock_ns=_CLOCK_NS, params={}).usable_envelope()
    assert chained.lut - plain.lut == 2 * stage.lut
    assert chained.dsp - plain.dsp == 2 * stage.dsp


def test_core_params_validate_declared_names_and_positive_values() -> None:
    # a declared parameter override on a chain-stage membership filter is accepted
    membership = CoreSpec(core="key-membership-filter", params={"KEY_SPACE": 6_000_000})
    spec = ScanCompositionSpec(
        name="q3-membership",
        lanes=(
            LaneSpec(
                cores=(
                    membership,
                    _BAR,
                )
            ),
        ),
    )
    assert spec.lanes[0].chain[0].params == {"KEY_SPACE": 6_000_000}

    # an undeclared parameter name is rejected
    with pytest.raises(CompositionError, match="no overridable parameter 'KEYSPACE'"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="key-membership-filter", params={"KEYSPACE": 6_000_000}),
                        _BAR,
                    )
                ),
            ),
        )
    # a core that declares no parameters rejects every override
    with pytest.raises(CompositionError, match="no overridable parameter 'KEY_SPACE' \\(declared: none\\)"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="datetime-format", params={"KEY_SPACE": 8}),
                        _BAR,
                    )
                ),
            ),
        )
    # type garbage is rejected at the field boundary, never coerced (True -> 1
    # would silently satisfy the positive-int contract)
    import pydantic

    for garbage in (True, 4.0):
        with pytest.raises(pydantic.ValidationError):
            CoreSpec(core="key-membership-filter", params={"KEY_SPACE": garbage})
    # a string is the ELEMENT TYPE spelling, and this parameter is a capacity,
    # not a type -- so "4" is refused by name rather than coerced to 4
    with pytest.raises(CompositionError, match="'KEY_SPACE' is not an element type"):
        CoreSpec(core="key-membership-filter", params={"KEY_SPACE": "4"})
    # non-positive / non-int values are rejected
    with pytest.raises(CompositionError, match="must be a positive int"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="key-membership-filter", params={"KEY_SPACE": 0}),
                        _BAR,
                    )
                ),
            ),
        )
    with pytest.raises(CompositionError, match="must be a positive int"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="key-membership-filter", params={"KEY_SPACE": -64}),
                        _BAR,
                    )
                ),
            ),
        )


def test_a_design_may_pick_an_element_type_by_name() -> None:
    """What the migration is FOR: a design says what its fields are, not how
    many bits they take."""
    typed = CoreSpec(core="row-predicate-filter", params={"FIELD_WIDTH": "int16"})
    ScanCompositionSpec(
        name="ok",
        lanes=(
            LaneSpec(
                cores=(
                    typed,
                    _BAR,
                )
            ),
        ),
    )
    # stored as the encoding, so everything downstream -- the `-generic` a
    # synthesis run passes, the measured coordinate it is priced against --
    # sees one integer form and never has to know how it was written
    assert typed.params == {"FIELD_WIDTH": 16}

    with pytest.raises(CompositionError, match="must be one of int16, int32, int64, got float32"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="row-predicate-filter", params={"FIELD_WIDTH": "float32"}),
                        _BAR,
                    )
                ),
            ),
        )
    with pytest.raises(CompositionError, match="names no element type"):
        CoreSpec(core="row-predicate-filter", params={"FIELD_WIDTH": "int32ish"})


def test_a_type_and_its_width_are_the_same_design() -> None:
    """int32 IS 32, so the two spellings are one cache key rather than two --
    a design cache that missed on spelling would rebuild an identical shell."""
    from dau_core.composition import spec_hash

    def spec(field: Any) -> ScanCompositionSpec:
        return ScanCompositionSpec(
            name="q6-where",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="row-predicate-filter", params={"FIELD_WIDTH": field}),
                        _BAR,
                    )
                ),
            ),
        )

    assert spec_hash(spec("int32")) == spec_hash(spec(32))


def test_minimum_constraint_mirrors_the_key_space_guard() -> None:
    # the dedup bitmap is at least 64 keys (one word of bits); rejected at
    # composition time, mirroring the core's RTL elaboration guard
    ScanCompositionSpec(name="ok", lanes=(LaneSpec(cores=(CoreSpec(core="streaming-dedup", params={"KEY_SPACE": 64}),)),))
    with pytest.raises(CompositionError, match="must be >= 64"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="streaming-dedup", params={"KEY_SPACE": 32}),)),))


def test_a_declared_zero_minimum_admits_zero() -> None:
    # the fixed-point cores guard FRACTIONAL_BITS to [0, 31] in RTL, and Q0
    # (an integer floor divide) is the whole point of the lower bound: the
    # blanket positive-int rule must not make a declared minimum 0 unreachable
    ScanCompositionSpec(
        name="ok",
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="fixed-point-divide", params={"FRACTIONAL_BITS": 0}),
                    _BAR,
                )
            ),
        ),
    )
    with pytest.raises(CompositionError, match="must be >= 0"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="fixed-point-divide", params={"FRACTIONAL_BITS": -1}),
                        _BAR,
                    )
                ),
            ),
        )


def test_maximum_constraint_mirrors_the_top_k_guard() -> None:
    # K must be in [1, 128]; the upper bound mirrors the core's RTL
    # elaboration guard
    ScanCompositionSpec(name="ok", lanes=(LaneSpec(cores=(CoreSpec(core="streaming-top-k", params={"K": 128}),)),))
    with pytest.raises(CompositionError, match="must be <= 128"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="streaming-top-k", params={"K": 129}),)),))


def test_choices_and_power_of_two_constraints_mirror_the_elaboration_guards() -> None:
    # the quad-stream widths are exactly 64 or 128 (the row-unpack OUT_WIDTH and
    # the dispatcher IN_WIDTH mirror their RTL elaboration guards), and
    # the dispatcher's mask decode needs a power-of-two NUM_PARTITIONS — all
    # rejected at composition time, never later as an HDL elaboration failure
    unpack_ok = CoreSpec(core="row-unpack", config=dict(_FRONT_UNPACK_CONFIG), params={"OUT_WIDTH": 128})
    # the wide unpack rides the matching-width dispatcher (broadcast is
    # 64-bit only, checked below)
    ScanCompositionSpec(
        name="ok",
        lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)),
        front_unpack=unpack_ok,
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"IN_WIDTH": 128}),
    )
    with pytest.raises(CompositionError, match="broadcast, which is 64-bit only"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(_BAR,)),), front_unpack=unpack_ok)
    with pytest.raises(CompositionError, match="must be one of 64, 128"):
        ScanCompositionSpec(
            name="bad",
            lanes=(LaneSpec(cores=(_BAR,)),),
            front_unpack=CoreSpec(core="row-unpack", config=dict(_FRONT_UNPACK_CONFIG), params={"OUT_WIDTH": 192}),
        )
    dispatcher_ok = CoreSpec(core="key-mask-dispatcher", params={"IN_WIDTH": 128})
    # the widths must agree end to end: IN_WIDTH=128 pairs with the wide unpack
    ScanCompositionSpec(name="ok", lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)), partitioner=dispatcher_ok, front_unpack=unpack_ok)
    # 192 is now legal (the 3-word record bus in whole-record framing), so
    # the invalid case has to be a width no framing produces
    with pytest.raises(CompositionError, match="must be one of 64, 128, 192, 256, 512"):
        ScanCompositionSpec(
            name="bad",
            lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)),
            partitioner=CoreSpec(core="key-mask-dispatcher", params={"IN_WIDTH": 96}),
        )
    with pytest.raises(CompositionError, match="must be a power of two"):
        ScanCompositionSpec(
            name="bad",
            lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)),
            partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 12}),
        )
    # the effective mask-mode partition count is the LANE count (the walker
    # derives NUM_PARTITIONS from it): three mask-mode lanes are rejected here,
    # not at Vivado elaboration
    with pytest.raises(CompositionError, match="must be a power of two in MASK mode"):
        ScanCompositionSpec(
            name="bad-derived",
            lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(3)),
            partitioner=CoreSpec(core="key-mask-dispatcher"),
        )
    # the exact-branch mode lifts the power-of-two requirement (q19's three
    # disjunct branches) — and an explicit MODE: 0 is a legal enumerated
    # choice, not a "non-positive" parameter
    ScanCompositionSpec(
        name="ok-exact",
        lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(3)),
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 3, "MODE": 1}),
    )
    ScanCompositionSpec(
        name="ok-mask-explicit-flag",
        lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)),
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4, "MODE": 0}),
    )
    # HASH keeps the power-of-two requirement: it shifts the product down to
    # the top log2(N) bits, so a non-power-of-two would index past the lanes
    ScanCompositionSpec(
        name="ok-hash",
        lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)),
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4, "MODE": 2}),
    )
    with pytest.raises(CompositionError, match="must be a power of two in HASH mode"):
        ScanCompositionSpec(
            name="bad-hash",
            lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(3)),
            partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 3, "MODE": 2}),
        )


@pytest.fixture
def vendor_core():
    """Register an unmeasured copy of one of our cores under another name,
    with its parameters edited, and drop it again afterwards."""
    from ccflow import ModelRegistry

    registry = ModelRegistry(name="vendor-tiles")
    ModelRegistry.root().add("vendor-tiles", registry)

    def register(base: str, name: str, **parameters: Any) -> str:
        definition = core(base)
        declared = {key: value for key, value in definition.parameters.items() if key not in parameters}
        declared.update({key: value for key, value in parameters.items() if value is not None})
        registry.add(name, definition.replace(name=name, parameters=declared, resources=None, measured_from=None))
        return name

    yield register
    ModelRegistry.root().remove("vendor-tiles")


def test_a_role_parameter_resolves_to_the_declared_default(vendor_core) -> None:
    """A parameter the composition reads off a core comes from the core's
    declared default: a dispatcher whose MODE defaults to
    EXACT_BRANCH takes three lanes, and one whose RECORD_INPUT defaults on
    frames whole records rather than the feed."""
    exact = core("key-mask-dispatcher").parameters["MODE"].replace(default=1)
    dispatcher = vendor_core("key-mask-dispatcher", "vendor-exact-dispatcher", MODE=exact)
    ScanCompositionSpec(name="ok", lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(3)), partitioner=CoreSpec(core=dispatcher))

    record = core("key-mask-dispatcher").parameters["RECORD_INPUT"].replace(default=1)
    width = core("key-mask-dispatcher").parameters["IN_WIDTH"].replace(default=192)
    dispatcher = vendor_core("key-mask-dispatcher", "vendor-record-dispatcher", RECORD_INPUT=record, IN_WIDTH=width)
    ScanCompositionSpec(name="ok", lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)), partitioner=CoreSpec(core=dispatcher))


def test_a_role_core_missing_its_contract_parameter_raises(vendor_core) -> None:
    """A key dispatcher without MODE, or a front unpacker without OUT_WIDTH,
    used to be treated as MASK mode and as 64 bits wide."""
    dispatcher = vendor_core("key-mask-dispatcher", "vendor-modeless-dispatcher", MODE=None)
    with pytest.raises(CompositionError, match="partitioner 'vendor-modeless-dispatcher' declares no MODE parameter"):
        ScanCompositionSpec(name="bad", lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)), partitioner=CoreSpec(core=dispatcher))

    unpacker = vendor_core("row-unpack", "vendor-widthless-unpack", OUT_WIDTH=None)
    with pytest.raises(CompositionError, match="front unpacker 'vendor-widthless-unpack' declares no OUT_WIDTH parameter"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(_BAR,)),), front_unpack=CoreSpec(core=unpacker, config=dict(_FRONT_UNPACK_CONFIG)))


def test_load_phase_shape_rules() -> None:
    # the two-phase load (v1): a membership chain stage binding cfg_load to the
    # reserved load_phase symbol is accepted; every malformed shape is
    # rejected with a specific error
    def membership(cfg_load="load_phase", key_space=None, extra=None):
        config = {"cfg_load": cfg_load, "cfg_mode": "1'b0", "cfg_kind": "2'd1"}
        if extra:
            config.update(extra)
        params = {"KEY_SPACE": key_space} if key_space else {}
        return CoreSpec(core="key-membership-filter", config=config, params=params)

    # the q3 shape: one lane, membership first, KEY_SPACE % 128 == 0
    ok = ScanCompositionSpec(
        name="q3",
        lanes=(
            LaneSpec(
                cores=(
                    membership(key_space=6_000_000),
                    _BAR,
                )
            ),
        ),
    )
    assert "key-membership-filter" in ok.core_names()

    # multi-lane broadcast: every lane loads its copy concurrently — legal
    ScanCompositionSpec(
        name="ok",
        lanes=tuple(
            LaneSpec(
                cores=(
                    membership(),
                    _BAR,
                )
            )
            for _ in range(2)
        ),
    )

    # a baked cfg_load literal stays single-phase: none of the rules engage
    ScanCompositionSpec(
        name="ok",
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="pair-key-filter", config={"cfg_key_mask": "32'd0", "cfg_key_match": "32'd0"}),
                    membership(cfg_load="1'b0"),
                    _BAR,
                )
            ),
        ),
    )

    # the reserved symbol on any port but cfg_load is rejected
    with pytest.raises(CompositionError, match="only cfg_load may"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        membership(cfg_load="1'b0", extra={"cfg_mode": "load_phase"}),
                        _BAR,
                    )
                ),
            ),
        )
    # a load core behind row stages: the shell bypasses them while the image
    # loads, and the lane counts as loading beside a lane that loads at chain[0]
    alu = CoreSpec(
        core="row-map-alu",
        config={
            "cfg_op": "3'd0",
            "cfg_dst_field": "2'd1",
            "cfg_src_a_field": "2'd1",
            "cfg_src_b_field": "2'd2",
            "cfg_shift": "5'd0",
        },
    )
    ScanCompositionSpec(name="ok", lanes=(LaneSpec(cores=(alu, membership(), _BAR)), LaneSpec(cores=(membership(), _BAR))))
    # one load core a lane: the image is bypassed to the first only
    with pytest.raises(CompositionError, match="one load core"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(membership(), alu, membership(), _BAR)),))
    # a load core is a chain stage: the lane's sink cannot bind the phase
    with pytest.raises(CompositionError, match="a load core must be a chain stage"):
        ScanCompositionSpec(
            name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="bar-aggregation", config={**_BAR.config, "cfg_load": "load_phase"}),)),)
        )
    # non-uniform lanes: a loadless lane would misread the image
    with pytest.raises(CompositionError, match="EVERY lane"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        membership(),
                        _BAR,
                    )
                ),
                LaneSpec(cores=(_BAR,)),
            ),
        )
    # a partition filter would filter the image
    with pytest.raises(CompositionError, match="partition filters"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="pair-key-filter", config={"cfg_key_mask": "32'd0", "cfg_key_match": "32'd0"}),
                        membership(),
                        _BAR,
                    )
                ),
            ),
        )
    # a front unpacker would re-slice the image words
    with pytest.raises(CompositionError, match="front unpacker"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        membership(),
                        _BAR,
                    )
                ),
            ),
            front_unpack=CoreSpec(core="row-unpack", config=dict(_FRONT_UNPACK_CONFIG)),
        )
    # the image must land on the 16-byte grid: KEY_SPACE % 128 != 0 rejected
    with pytest.raises(CompositionError, match="multiple of 128"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        membership(key_space=192),
                        _BAR,
                    )
                ),
            ),
        )
    # a shared partitioner would scatter the image across lanes
    with pytest.raises(CompositionError, match="shared partitioner"):
        ScanCompositionSpec(
            name="bad",
            lanes=tuple(
                LaneSpec(
                    cores=(
                        membership(),
                        _BAR,
                    )
                )
                for _ in range(4)
            ),
            partitioner=CoreSpec(core="range-partitioner", config={"cfg_splitters": "{32'h1, 32'h2, 32'h3}"}),
        )
    # load capability is registry truth: a core without a load_image kind
    # cannot be phase-bound even at chain[0]
    with pytest.raises(CompositionError, match="declares no load_image"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(
                            core="row-map-alu",
                            config={
                                "cfg_load": "load_phase",
                                "cfg_op": "3'd0",
                                "cfg_dst_field": "2'd1",
                                "cfg_src_a_field": "2'd1",
                                "cfg_src_b_field": "2'd2",
                                "cfg_shift": "5'd0",
                            },
                        ),
                        _BAR,
                    )
                ),
            ),
        )
    # the hash join's QUAD_ROWS image is 16-byte build rows — always on the
    # grid, so no KEY_SPACE % 128 rule (192 is legal here)
    ScanCompositionSpec(
        name="ok",
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="broadcast-hash-join", config={"cfg_load": "load_phase", "cfg_out_sel": "2'd0"}, params={"KEY_SPACE": 192}),
                    _BAR,
                )
            ),
        ),
    )


def test_param_override_is_validated_on_the_lane_core_and_partition_slots() -> None:
    # the lane-core slot validates its params
    with pytest.raises(CompositionError, match="lane sink 'bar-aggregation' has no overridable parameter 'KEY_SPACE'"):
        ScanCompositionSpec(
            name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="bar-aggregation", config=dict(_BAR.config), params={"KEY_SPACE": 8}),)),)
        )
    # the partition slot validates its params too
    with pytest.raises(CompositionError, match="lane partition 'pair-key-filter' has no overridable parameter 'KEY_SPACE'"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="pair-key-filter", params={"KEY_SPACE": 8}),
                        _BAR,
                    )
                ),
            ),
        )


def test_key_space_override_must_match_the_declared_multiple() -> None:
    # the membership bitmap is KEY_SPACE/64 words, so KEY_SPACE must be a positive multiple of 64
    for ok in (64, 128, 6_000_000):
        ScanCompositionSpec(
            name="ok",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="key-membership-filter", params={"KEY_SPACE": ok}),
                        _BAR,
                    )
                ),
            ),
        )
    with pytest.raises(CompositionError, match="must be a positive multiple of 64"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="key-membership-filter", params={"KEY_SPACE": 65}),
                        _BAR,
                    )
                ),
            ),
        )
    # the hash join's slot table is clog2(KEY_SPACE)-addressed, so any positive KEY_SPACE is valid
    ScanCompositionSpec(
        name="ok",
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="broadcast-hash-join", params={"KEY_SPACE": 100}),
                    _BAR,
                )
            ),
        ),
    )


def test_shared_partitioner_params_are_validated() -> None:
    # the shared-partitioner slot now validates its params (the slot previously bypassed validation)
    with pytest.raises(CompositionError, match="partitioner 'key-membership-filter' has no overridable parameter 'TYPO'"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(_BAR,)),), partitioner=CoreSpec(core="key-membership-filter", params={"TYPO": 1}))
    with pytest.raises(CompositionError, match="partitioner 'key-membership-filter' parameter 'KEY_SPACE' must be a positive multiple of 64"):
        ScanCompositionSpec(
            name="bad", lanes=(LaneSpec(cores=(_BAR,)),), partitioner=CoreSpec(core="key-membership-filter", params={"KEY_SPACE": 65})
        )


def test_a_sized_core_prices_at_its_size_not_its_default() -> None:
    """A parameter that changes the hardware has to change the price.

    This assertion used to be the OPPOSITE -- that a 6M-key membership
    filter priced identically to a default 4096-key one -- and it was true
    only because the core carried a scalar envelope that answered every
    KEY_SPACE with the same numbers. The membership filter is a BITMAP, so
    its BRAM cost IS the key space: 1 BRAM36 at 4096, 192 at 6,000,000,
    which is 57% of the Artix's 335 budgeted blocks. Every composition
    using the silicon-proven configuration was priced at 1/192 of the BRAM
    it actually places.
    """
    membership = CoreSpec(core="key-membership-filter", params={"KEY_SPACE": 6_000_000})
    priced = _priced(
        ScanCompositionSpec(
            name="q3",
            lanes=(
                LaneSpec(
                    cores=(
                        membership,
                        _BAR,
                    )
                ),
            ),
        )
    )
    default_sized = _priced(
        ScanCompositionSpec(
            name="q3-default",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="key-membership-filter"),
                        _BAR,
                    )
                ),
            ),
        )
    )
    assert priced.bram36 - default_sized.bram36 == 191.0, (priced.bram36, default_sized.bram36)
    assert priced.lut > default_sized.lut


_FRONT_UNPACK_CONFIG = {
    "cfg_field0_offset": "6'd0",
    "cfg_field0_width": "6'd32",
    "cfg_field0_signed": "1'b0",
    "cfg_field1_offset": "6'd32",
    "cfg_field1_width": "6'd27",
    "cfg_field1_signed": "1'b0",
    "cfg_field2_offset": "6'd0",
    "cfg_field2_width": "6'd1",
    "cfg_field2_signed": "1'b0",
    "cfg_field3_offset": "6'd0",
    "cfg_field3_width": "6'd1",
    "cfg_field3_signed": "1'b0",
    "cfg_layout": "2'd0",
    "cfg_bypass": "1'b0",
}


def _front_unpack() -> CoreSpec:
    return CoreSpec(core="row-unpack", config=dict(_FRONT_UNPACK_CONFIG))


def test_front_unpack_validates_and_reaches_core_names_and_resources() -> None:
    # a broadcast-fan-out composition gains a front unpacker before the fan-out
    spec = ScanCompositionSpec(name="bar-noc-packed", lanes=bar_noc_spec().lanes, front_unpack=_front_unpack())
    assert "row-unpack" in spec.core_names()
    # the front unpacker's envelope is added on top of the fan-out shape
    priced = _priced(spec)
    without = _priced(bar_noc_spec())
    assert priced.lut - without.lut == _core_lut("row-unpack")
    # it coexists with a shared partitioner too (still one clean-key row into the fan-out)
    partitioned = ScanCompositionSpec(
        name="sorted-scan-packed", lanes=sorted_scan_spec().lanes, partitioner=_range_partitioner(4), front_unpack=_front_unpack()
    )
    assert "row-unpack" in partitioned.core_names()


def test_front_unpack_rejects_a_non_unpack_core() -> None:
    with pytest.raises(CompositionError, match="does not declare the 'front-unpack' role"):
        ScanCompositionSpec(name="bad", lanes=bar_noc_spec().lanes, front_unpack=_BAR)
    with pytest.raises(CompositionError, match="does not declare the 'front-unpack' role"):
        ScanCompositionSpec(name="bad", lanes=bar_noc_spec().lanes, front_unpack=CoreSpec(core="pair-key-filter"))


def test_front_unpack_less_composition_is_unchanged() -> None:
    spec = bar_noc_spec()
    assert spec.front_unpack is None
    assert "row-unpack" not in spec.core_names()
    assert _priced(spec) == _priced(bar_noc_spec())


def test_exactly_one_success_close_out_per_lane_is_enforced() -> None:
    # a close-out-on-success core mid-chain would leave a second pending
    # status after the writer consumed the first: rejected up front
    with pytest.raises(CompositionError, match="chain stage 'int32-keyed-predicate-filter' emits a success close-out"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="int32-keyed-predicate-filter"),
                        _BAR,
                    )
                ),
            ),
        )
    # a silent-on-success terminal would leave the record writer waiting for
    # a close-out that never comes on any batch that forwards rows
    with pytest.raises(CompositionError, match="sink 'row-predicate-filter' is silent on success"):
        ScanCompositionSpec(name="bad", lanes=(LaneSpec(cores=(CoreSpec(core="row-predicate-filter"),)),))


def test_a_lane_reads_its_partition_chain_and_sink_from_the_core_order() -> None:
    key_filter = CoreSpec(core="pair-key-filter", config={"cfg_key_mask": "32'd3", "cfg_key_match": "32'd1"})
    stage = CoreSpec(core="row-predicate-filter")

    lane = LaneSpec(cores=(key_filter, stage, _BAR))
    assert (lane.partition, lane.chain, lane.sink) == (key_filter, (stage,), _BAR)

    # the partition filter is the FIRST core; later in the lane the same core
    # is a chain stage
    lane = LaneSpec(cores=(stage, key_filter, _BAR))
    assert (lane.partition, lane.chain, lane.sink) == (None, (stage, key_filter), _BAR)

    # a first core without the lane-partition role is a chain stage
    lane = LaneSpec(cores=(stage, _BAR))
    assert (lane.partition, lane.chain, lane.sink) == (None, (stage,), _BAR)

    with pytest.raises(CompositionError, match="a lane needs at least one core"):
        LaneSpec(cores=())


def test_spec_canonical_round_trip_and_hash_stability() -> None:
    from dau_core.composition import canonical_spec_json, spec_from_canonical, spec_hash

    spec = bar_noc_spec()
    text = canonical_spec_json(spec)
    rebuilt = spec_from_canonical(text)
    assert rebuilt == spec
    assert spec_hash(rebuilt) == spec_hash(spec)
    assert canonical_spec_json(rebuilt) == text


def test_spec_hash_is_config_order_insensitive_and_content_sensitive() -> None:
    from dau_core.composition import spec_hash

    def build(config):
        return ScanCompositionSpec(name="t", lanes=(LaneSpec(cores=(CoreSpec(core="bar-aggregation", config=config),)),))

    a = build({"cfg_mode": "2'd0", "cfg_row_count": "64'd0"})
    b = build({"cfg_row_count": "64'd0", "cfg_mode": "2'd0"})  # same content, other insertion order
    c = build({"cfg_mode": "2'd1", "cfg_row_count": "64'd0"})  # different content
    assert spec_hash(a) == spec_hash(b)
    assert spec_hash(a) != spec_hash(c)


def test_spec_hash_pinned_fixture() -> None:
    """The design-cache key must be stable across releases: ANY change to
    the canonical form — field ordering, a new or changed spec field or
    default, hash construction — fails HERE, loudly, and must bump
    SPEC_CANONICAL_VERSION deliberately (defaults are included precisely so
    a changed default changes the key instead of colliding).

    The hash also covers the cores' RTL, which moves with every HDL edit, so
    the pin is on the canonical text's digest and the version prefix."""
    import hashlib

    from dau_core.composition import SPEC_CANONICAL_VERSION, canonical_spec_json, canonical_version, spec_hash

    spec = ScanCompositionSpec(
        name="pinned",
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="pair-key-filter", config={"cfg_key_mask": "32'd3", "cfg_key_match": "32'd1"}),
                    CoreSpec(core="bar-aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),
                )
            ),
        ),
        burst_beats=16,
    )
    # canonical version 7: the palette dropped its width-named entries, so a
    # version-6 text can spell a core this registry cannot resolve. The digest
    # below moved twice under an UNCHANGED 6 while that rename walked the
    # families (2026-08-17, 2026-08-18) on the reading that a rename changes
    # the canonical form's VALUES and not its FORM. It changes both: the
    # palette is the text's alphabet, and a text nobody can read has not
    # merely changed value.
    #
    # This fixture is also the honest price of the bump. Its digest is
    # UNCHANGED across it — `bar-aggregation` and `pair-key-filter` both kept
    # their names — so the design is filed under a new key for a spelling it
    # never used. That cost is real, bounded, and the smaller half of the
    # asymmetry: a design nobody can look up is rebuilt once, where a design
    # read against the wrong palette is mis-recognized every time.
    #
    # canonical version 9: a lane is one ordered list of cores, so the form
    # and this digest both moved.
    #
    # canonical version 10: the spec gained sort_engine, which every text
    # now spells (as null here), so the digest moved again.
    #
    # canonical version 11: the spec gained reconfigurable (false here).
    #
    # canonical version 12: the front unpack holds built-in layouts. This
    # spec has no front, so its text is the same under a new prefix.
    #
    # canonical version 13: the hash covers the RTL as well; the text is
    # unchanged.
    assert hashlib.sha256(canonical_spec_json(spec).encode()).hexdigest() == "c23f20a9812fc638ab391f749d559566f8338dc69e57155040c108aa3e136677"
    assert canonical_version(spec_hash(spec)) == SPEC_CANONICAL_VERSION == "13"


def test_spec_hash_moves_with_the_rtl(monkeypatch) -> None:
    """A core's RTL edited after a build must file the rebuilt design under a
    new key: the old bitstream otherwise answers a lookup for the new RTL,
    and its BUILD_ID tells a flash the board already runs it."""
    from dau_core import composition
    from dau_core.composition import design_hdl_closure, spec_hash

    spec = bar_noc_spec()
    closure = design_hdl_closure(spec)
    assert {name.rsplit("/", 1)[-1] for name, _ in closure} >= {core(name).source for name in spec.core_names()}
    before = spec_hash(spec)
    edited = ((closure[0][0], "0" * 64), *closure[1:])
    monkeypatch.setattr(composition, "design_hdl_closure", lambda _: edited)
    assert spec_hash(spec) != before


def test_spec_from_canonical_revalidates() -> None:
    """A tampered canonical form fails registry validation, never builds."""
    from dau_core.composition import canonical_spec_json, spec_from_canonical

    text = canonical_spec_json(bar_noc_spec())
    tampered = text.replace("bar-aggregation", "row-map-alu")  # silent-on-success: illegal terminal
    with pytest.raises(CompositionError):
        spec_from_canonical(tampered)


def test_a_build_id_names_the_board_as_well_as_the_spec() -> None:
    """One spec built for two boards is two images, so two ids; the same
    spec and board is one id, pinned so a change to the derivation is a
    deliberate one."""
    from dau_core.composition import build_id

    spec_hash = "7:8ad964f74ebf680e83774747c8e601278e2fcd19eb50a6ff102b3c487d3e3c7f"
    assert build_id(spec_hash, "probe-a") != build_id(spec_hash, "probe-b")
    assert build_id(spec_hash, "probe-a") == build_id(spec_hash, "probe-a")
    assert build_id("7:" + "0" * 64, "probe-a") != build_id(spec_hash, "probe-a")
    assert build_id(spec_hash, "probe-b") == 0x5EA847EA6197D1EF
    with pytest.raises(ValueError, match="empty platform"):
        build_id(spec_hash, "")
    with pytest.raises(ValueError, match="no canonical-form version prefix"):
        build_id(spec_hash.split(":", 1)[1], "probe-b")


def test_canonical_version_reads_the_prefix_a_recorded_hash_carries() -> None:
    """The prefix is what a reader has instead of the palette that wrote the
    text beside it, so it has to be readable without one."""
    from dau_core.composition import SPEC_CANONICAL_VERSION, canonical_version, spec_hash

    assert canonical_version(spec_hash(bar_noc_spec())) == SPEC_CANONICAL_VERSION
    assert canonical_version("6:8a4ccc7143cbc80f") == "6"
    for malformed in ("8a4ccc7143cbc80f", ":8a4ccc7143cbc80f", ""):
        with pytest.raises(ValueError, match="canonical-form version prefix"):
            canonical_version(malformed)


def test_a_text_recorded_under_an_older_palette_is_refused_by_version_not_by_parse() -> None:
    """The defect this boundary closes, in one place.

    A build manifest written before the width-named cores were renamed
    records a canonical text naming them. Reading it against today's
    registry raises `UnknownCoreError` — an error about a missing core, from
    a design that is built, flashed and answering. The version prefix beside
    the text is the fact that says the text predates this palette, and it
    says so without a parse.
    """
    from dau_core.composition import SPEC_CANONICAL_VERSION, canonical_spec_json, canonical_version, spec_from_canonical
    from dau_core.registry import UnknownCoreError

    recorded_hash = "6:8a4ccc7143cbc80f7f60edc0c1c48f30cd7ba8e07dbb1ee9fbbb37f0c2a0f3a2"
    recorded_text = canonical_spec_json(bar_noc_spec()).replace('"bar-aggregation"', '"int32-bar-aggregation"')

    assert canonical_version(recorded_hash) != SPEC_CANONICAL_VERSION
    with pytest.raises(UnknownCoreError, match="int32-bar-aggregation"):
        spec_from_canonical(recorded_text)


def test_spec_hash_stable_when_defaults_are_explicit() -> None:
    from dau_core.composition import spec_hash

    implicit = ScanCompositionSpec(name="t", lanes=(LaneSpec(cores=(CoreSpec(core="bar-aggregation"),)),))
    explicit = ScanCompositionSpec(
        name="t",
        lanes=(LaneSpec(cores=(CoreSpec(core="bar-aggregation", config={}, params={}),)),),
        burst_beats=32,
        addr_width=32,
        partitioner=None,
        front_unpack=None,
    )
    assert spec_hash(implicit) == spec_hash(explicit)


def test_handle_table_capacity_is_design_identity_and_inert_at_zero() -> None:
    """A handle table is HARDWARE — a table of flops and a resolve stage in
    front of the reader — so a design that carries one must not share a cache
    key with one that does not, and eight slots is not sixteen. Zero is the
    no-table default: a spec that never mentions it keeps the shape it has
    today and round-trips unchanged."""
    from dau_core.composition import canonical_spec_json, spec_from_canonical, spec_hash

    lane = LaneSpec(cores=(CoreSpec(core="bar-aggregation"),))
    plain = ScanCompositionSpec(name="t", lanes=(lane,))
    tabled = ScanCompositionSpec(name="t", lanes=(lane,), handle_table_capacity=8)
    assert plain.handle_table_capacity == 0
    assert spec_hash(plain) != spec_hash(tabled)
    assert spec_hash(tabled) != spec_hash(ScanCompositionSpec(name="t", lanes=(lane,), handle_table_capacity=16))

    text = canonical_spec_json(plain)
    assert '"handle_table_capacity":0' in text  # defaults are included, which is what makes the miss a miss and not a collision
    rebuilt = spec_from_canonical(text)
    assert rebuilt == plain
    assert rebuilt.handle_table_capacity == 0
    assert canonical_spec_json(spec_from_canonical(canonical_spec_json(tabled))) == canonical_spec_json(tabled)

    with pytest.raises(CompositionError, match="handle_table_capacity must be 0"):
        ScanCompositionSpec(name="t", lanes=(lane,), handle_table_capacity=-1)


def test_wide_data_width_composition_rules() -> None:
    """The canonical spec mirrors the walker's width rules: a wide feed
    needs a dispatcher (broadcast is 64-bit only), wide packed reads are a
    typed follow-up, and the tier set is closed."""
    lane = LaneSpec(cores=(CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}),))
    with pytest.raises(CompositionError, match="broadcast is 64-bit only"):
        ScanCompositionSpec(name="bad", lanes=(lane,), data_width=256)
    with pytest.raises(CompositionError, match="must be 64/128/256/512"):
        ScanCompositionSpec(name="bad", lanes=(lane,), data_width=96)
    wide = ScanCompositionSpec(
        name="wide",
        lanes=(lane,) * 4,
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"IN_WIDTH": 512}),
        data_width=512,
    )
    assert wide.data_width == 512
    # and it round-trips the canonical form
    from dau_core.composition import canonical_spec_json, spec_from_canonical

    assert spec_from_canonical(canonical_spec_json(wide)).data_width == 512


def test_throughput_reproduces_the_measured_rate_ladder():
    """The rate model recomputes silicon: 64-bit two-beat = 1/2 row/cycle
    (~99 ms q6), the 512-bit dispatch feed = 1 (the serializer, 60.3 ms
    measured 2026-07-30), and MORE LANES DO NOT HELP past the dispatcher's
    declared ingest — the motivation for the wide-sum lane / distributor."""
    from fractions import Fraction

    from dau_core.composition import CoreSpec, LaneSpec, ScanCompositionSpec, throughput_rows_per_cycle

    lane = LaneSpec(cores=(CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}),))
    dispatcher = CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4})
    wide_dispatcher = CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4, "IN_WIDTH": 512})

    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 4)) == Fraction(1, 2)
    # the dispatcher's own 64-bit two-beat framing halves it before the lanes
    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 4, partitioner=dispatcher, data_width=64)) == Fraction(1, 2)
    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 4, partitioner=wide_dispatcher, data_width=512)) == Fraction(1)
    # dispatcher-capped (the serializer): 8 lanes buy nothing until multi-row lands
    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 8, partitioner=wide_dispatcher, data_width=512)) == Fraction(1)
    # two lanes still meet the serializer's one row per cycle
    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 2, partitioner=wide_dispatcher, data_width=512)) == Fraction(1)
    # the width-coupling gate: a wide feed into a 64-bit-framed dispatcher
    # is a miswiring, refused at construction
    import pytest as _pytest

    from dau_core.composition import CompositionError

    with _pytest.raises(CompositionError, match="does not match the 512-bit feed framing"):
        ScanCompositionSpec(name="t", lanes=(lane,) * 4, partitioner=dispatcher, data_width=512)


def test_throughput_packed_front_re_times_delivery():
    from fractions import Fraction

    from dau_core.composition import CoreSpec, LaneSpec, ScanCompositionSpec, throughput_rows_per_cycle

    lane = LaneSpec(cores=(CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}),))
    dispatcher = CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4})
    wide_dispatcher = CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4, "IN_WIDTH": 128})
    narrow = CoreSpec(core="row-unpack")
    wide = CoreSpec(core="row-unpack", params={"OUT_WIDTH": 128})

    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 4, partitioner=dispatcher, front_unpack=narrow)) == Fraction(1, 2)
    assert throughput_rows_per_cycle(ScanCompositionSpec(name="t", lanes=(lane,) * 4, partitioner=wide_dispatcher, front_unpack=wide)) == Fraction(1)


def test_the_wide_lane_shape_composes_and_rate_matches():
    """The wide lane: one lane of wide-row-stream stages consuming reader
    beats directly — SLOTS rows per cycle, no partitioner. The q6 shape at
    512 rates 4 rows/cycle (the parallel-row target)."""
    from fractions import Fraction

    from dau_core.composition import throughput_rows_per_cycle

    wide_sum = CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"})
    wide_pred = CoreSpec(core="wide-row-predicate-filter", config={})
    wide_map = CoreSpec(core="wide-row-map-alu", config={})

    spec = ScanCompositionSpec(
        name="w",
        lanes=(
            LaneSpec(
                cores=(
                    wide_pred,
                    wide_map,
                    wide_sum,
                )
            ),
        ),
        data_width=512,
    )
    assert throughput_rows_per_cycle(spec) == Fraction(4)
    # no broadcast is placed: source closure and pricing must not count one
    assert "stream-broadcast" not in spec.core_names()

    # the wide CORES carry measured points at this coordinate, so pricing
    # resolves rather than raising. The composite `measured` flag is False
    # because the scan infrastructure cores are still on scalar envelopes,
    # which cannot answer for a specific part -- that is the flag doing its
    # job, not a failure to price.
    priced = _priced(spec)
    assert priced.lut > 0
    # SLOTS=1 gives the 128-bit tier a full-rate lane with no dispatcher
    narrow = ScanCompositionSpec(
        name="w1",
        lanes=(LaneSpec(cores=(CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 1}),)),),
        data_width=128,
    )
    assert throughput_rows_per_cycle(narrow) == Fraction(1)


def test_several_wide_lanes_share_the_beat_through_the_broadcast():
    """Wide lanes behind one feed: the stream broadcast fans the whole beat
    out at its width, every lane sees every row, and the slowest lane sets
    the rate. One wide lane still takes the stream directly."""
    from fractions import Fraction

    from dau_core.composition import throughput_rows_per_cycle

    def lane(mask: str) -> LaneSpec:
        return LaneSpec(
            cores=(
                CoreSpec(core="wide-row-predicate-filter", params={"SLOTS": 4}),
                CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": mask}, params={"SLOTS": 4}),
            )
        )

    front = CoreSpec(core="row-unpack", params={"OUT_WIDTH": 512})
    spec = ScanCompositionSpec(name="w", lanes=(lane("4'b0110"), lane("4'b1110")), front_unpack=front, data_width=256)

    assert spec.wide_fanout_width() == 512
    assert "stream-broadcast" in spec.core_names()
    assert throughput_rows_per_cycle(spec) == Fraction(4)
    single = ScanCompositionSpec(name="w1", lanes=(lane("4'b0110"),), front_unpack=front, data_width=256)
    assert single.wide_fanout_width() is None
    assert "stream-broadcast" not in single.core_names()

    # the fan-out prices from its measured point at the beat width
    two = estimated_resources(spec, part="xc7k325tffg900-2", clock_ns=8.0)
    one = estimated_resources(single, part="xc7k325tffg900-2", clock_ns=8.0)
    assert two.lut > one.lut


def test_wide_combinational_core_pipeline_depth_bounds_are_enforced():
    wide_sum = CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"})

    for core_name in ("wide-row-predicate-filter", "wide-row-map-alu"):
        for depth in (1, 8):
            stage = CoreSpec(core=core_name, config={}, params={"PIPELINE_DEPTH": depth})
            ScanCompositionSpec(
                name="ok",
                lanes=(
                    LaneSpec(
                        cores=(
                            stage,
                            wide_sum,
                        )
                    ),
                ),
                data_width=512,
            )
        with pytest.raises(CompositionError, match="must be a positive int"):
            stage = CoreSpec(core=core_name, config={}, params={"PIPELINE_DEPTH": 0})
            ScanCompositionSpec(
                name="bad",
                lanes=(
                    LaneSpec(
                        cores=(
                            stage,
                            wide_sum,
                        )
                    ),
                ),
                data_width=512,
            )
        with pytest.raises(CompositionError, match="must be <= 8"):
            stage = CoreSpec(core=core_name, config={}, params={"PIPELINE_DEPTH": 9})
            ScanCompositionSpec(
                name="bad",
                lanes=(
                    LaneSpec(
                        cores=(
                            stage,
                            wide_sum,
                        )
                    ),
                ),
                data_width=512,
            )


def test_the_wide_lane_shape_rules_are_enforced():
    wide_sum = CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"})
    wide_lane = LaneSpec(cores=(wide_sum,))
    # data_width must equal SLOTS x 128
    with pytest.raises(CompositionError, match="SLOTS x 128"):
        ScanCompositionSpec(name="bad", lanes=(wide_lane,))
    # every lane wide: a narrow lane cannot share the wide beat
    with pytest.raises(CompositionError, match="every lane must be wide"):
        ScanCompositionSpec(name="bad", lanes=(wide_lane, LaneSpec(cores=(_BAR,))), data_width=512)
    # SLOTS must agree across lanes
    with pytest.raises(CompositionError, match="lane 1 terminal has 2"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                wide_lane,
                LaneSpec(cores=(CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 2}),)),
            ),
            data_width=512,
        )
    # no partitioner
    with pytest.raises(CompositionError, match="cannot feed it"):
        ScanCompositionSpec(
            name="bad",
            lanes=(wide_lane,),
            partitioner=CoreSpec(core="key-mask-dispatcher", params={"IN_WIDTH": 512}),
            data_width=512,
        )
    # every stage wide: a 64-bit chain stage cannot wire into the wide beat
    with pytest.raises(CompositionError, match="mixed framings cannot wire"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="row-map-alu", config={}),
                        wide_sum,
                    )
                ),
            ),
            data_width=512,
        )
    # SLOTS must agree across the lane
    with pytest.raises(CompositionError, match="SLOTS disagree"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="wide-row-map-alu", config={}, params={"SLOTS": 2}),
                        wide_sum,
                    )
                ),
            ),
            data_width=512,
        )
    # a wide stage inside a NARROW lane is still a mixed framing
    with pytest.raises(CompositionError, match="wide-row-stream"):
        ScanCompositionSpec(
            name="bad",
            lanes=(
                LaneSpec(
                    cores=(
                        CoreSpec(core="wide-row-map-alu", config={}),
                        _BAR,
                    )
                ),
            ),
        )


def test_wide_row_stream_cores_are_refused_in_the_partitioner_slot() -> None:
    with pytest.raises(CompositionError, match="not a wide chain stage"):
        ScanCompositionSpec(
            name="bad",
            lanes=tuple(LaneSpec(cores=(_BAR,)) for _ in range(4)),
            partitioner=CoreSpec(core="wide-row-predicate-filter", config={}),
        )


def test_the_fused_chain_shape_is_declared_not_inferred() -> None:
    """A terminal-shaped core mid-lane (a top-k feeding an aggregator)
    composes only when the spec DECLARES the fused chain: the refusal still
    catches an aggregator dropped into a chain by accident, while the
    declaration says the caller accepts that mid-stage close-outs are
    drained and only their errors reach the lane status."""
    lane = LaneSpec(cores=(CoreSpec(core="streaming-top-k"), _BAR))
    with pytest.raises(CompositionError, match="fused_chain=True"):
        ScanCompositionSpec(name="hero", lanes=(lane,))

    spec = ScanCompositionSpec(name="hero", lanes=(lane,), fused_chain=True)
    assert spec.fused_chain is True
    # the flag is part of the design's identity: it changes the emitted
    # status glue, so two otherwise-identical specs must not share a key
    from dau_core.composition import spec_hash

    plain_lane = LaneSpec(cores=(CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}),))
    a = ScanCompositionSpec(name="p", lanes=(plain_lane,))
    b = ScanCompositionSpec(name="p", lanes=(plain_lane,), fused_chain=True)
    assert spec_hash(a) != spec_hash(b)


def test_stream_shape_mismatch_names_both_cores_and_shapes() -> None:
    gather = CoreSpec(core="int32-record-gather", params={"IN_WORDS": 7, "OUT_WORDS": 3})
    spec = ScanCompositionSpec(name="mismatch", lanes=(LaneSpec(cores=(gather, CoreSpec(core="grouped-field-aggregation"))),))
    assert stream_shape_mismatches(spec) == (
        ("lane 0: producer 'int32-record-gather' emits 3-word records, but consumer 'grouped-field-aggregation' expects 2-word records"),
    )


def test_stream_shape_mismatches_include_front_feed_and_partitioner() -> None:
    spec = ScanCompositionSpec(
        name="front-mismatch",
        lanes=(LaneSpec(cores=(CoreSpec(core="grouped-field-aggregation", params={"SUM_FIELDS": 1}),)),),
        front_unpack=CoreSpec(core="row-unpack"),
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"RECORD_WORDS": 3}),
    )
    assert stream_shape_mismatches(spec) == (
        ("front feed: producer 'row-unpack' emits 2-word records, but consumer 'key-mask-dispatcher' expects 3-word records"),
    )


def test_selectivity_reconciles_the_model_with_q6_silicon() -> None:
    """The rate benches measured the q6 map stage at one row per SEVEN
    cycles standalone, which made the no-selectivity model predict 1/7
    for q6 — 3.4x below the 0.483 rows/cycle silicon actually ran. Both
    numbers are right: two predicates upstream pass ~2% of rows, so the
    map never binds the feed. Charging each stage against the rows that
    reach it restores agreement, and the worst case stays the default
    because selectivity is data-dependent."""
    from fractions import Fraction

    from dau_core.composition import throughput_rows_per_cycle

    predicate = {
        "cfg_field0": "2'd0",
        "cfg_op0": "3'd6",
        "cfg_constant0": "32'd0",
        "cfg_combine01": "2'd0",
        "cfg_field1": "2'd0",
        "cfg_op1": "3'd0",
        "cfg_constant1": "32'd0",
        "cfg_combine2": "2'd0",
        "cfg_field2": "2'd0",
        "cfg_op2": "3'd0",
        "cfg_constant2": "32'd0",
    }
    row_map = {
        "cfg_op": "3'd4",
        "cfg_dst_field": "2'd1",
        "cfg_src_a_field": "2'd1",
        "cfg_src_b_field": "2'd2",
        "cfg_shift": "5'd15",
    }
    lane = LaneSpec(
        cores=(
            CoreSpec(core="row-predicate-filter", config=predicate),
            CoreSpec(core="row-predicate-filter", config=predicate),
            CoreSpec(core="row-map-alu", config=row_map),
            CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}),
        )
    )
    q6 = ScanCompositionSpec(name="q6-scan", lanes=(lane,) * 4)

    # default: every stage charged as if every row reached it
    assert throughput_rows_per_cycle(q6) == Fraction(1, 7)

    # q6's measured funnel: 6,001,215 rows in, 114,160 out. One entry per
    # chain stage plus the terminal (what LEAVES the last stage).
    passes = (Fraction(1), Fraction(1, 5), Fraction(114160, 6001215), Fraction(114160, 6001215))
    with_selectivity = throughput_rows_per_cycle(q6, stage_pass_fractions=dict.fromkeys(range(4), passes))
    assert with_selectivity == Fraction(1, 2)
    silicon = Fraction(6001215, 99) / Fraction(125_000)  # 6.0M rows / 99.3 ms at 125 MHz
    assert abs(float(with_selectivity) - float(silicon)) / float(silicon) < 0.05

    with pytest.raises(CompositionError, match="pass fractions"):
        throughput_rows_per_cycle(q6, stage_pass_fractions={0: (Fraction(1),)})
    with pytest.raises(CompositionError, match=r"\[0, 1\]"):
        throughput_rows_per_cycle(q6, stage_pass_fractions=dict.fromkeys(range(4), (Fraction(2),) * 4))

    # a stage nothing reaches cannot bind the feed (and must not divide by zero)
    starved = dict.fromkeys(range(4), (Fraction(1), Fraction(0), Fraction(0), Fraction(0)))
    assert throughput_rows_per_cycle(q6, stage_pass_fractions=starved) == Fraction(1, 2)

    # under a shared partitioner the lane rates are SUMMED, which key routing
    # cannot honour when lanes differ: refuse rather than overpredict
    dispatched = ScanCompositionSpec(
        name="q6-dispatch",
        lanes=(lane,) * 4,
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4}),
    )
    uneven = {0: passes, 1: (Fraction(1), Fraction(1), Fraction(1), Fraction(1)), 2: passes, 3: passes}
    with pytest.raises(CompositionError, match="identical across partitioned lanes"):
        throughput_rows_per_cycle(dispatched, stage_pass_fractions=uneven)


def test_lane_result_bytes_follow_the_sink() -> None:
    from dau_core.composition import lane_result_bytes

    one_record = LaneSpec(cores=(CoreSpec(core="row-map-alu", config={}), CoreSpec(core="field-sum-aggregation", config={})))
    assert lane_result_bytes(one_record) == 5 * 8
    table = LaneSpec(cores=(CoreSpec(core="wide-group-table-sum", config={}, params={"GROUP_BITS": 9}),))
    assert lane_result_bytes(table) == 512 * 6 * 8
    top_k = LaneSpec(cores=(CoreSpec(core="streaming-top-k", config={}, params={"K": 10}),))
    assert lane_result_bytes(top_k) == 10 * 2 * 8
    # a sink whose result grows with its input declares no bound
    assert lane_result_bytes(LaneSpec(cores=(CoreSpec(core="grouped-field-sum-aggregation", config={}),))) is None


def test_throughput_breakdown_names_the_binding_stage() -> None:
    from fractions import Fraction

    from dau_core.composition import StageRate, throughput_breakdown, throughput_rows_per_cycle

    terminal = CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"})
    mapped = LaneSpec(
        cores=(
            CoreSpec(core="row-map-alu", config={}),
            terminal,
        )
    )
    plain = LaneSpec(cores=(terminal,))
    broadcast = ScanCompositionSpec(name="t", lanes=(mapped, plain))

    breakdown = throughput_breakdown(broadcast)
    assert breakdown.rows_per_cycle == throughput_rows_per_cycle(broadcast) == Fraction(1, 7)
    assert breakdown.stages == (
        StageRate("reader", "axi-burst-reader", None, Fraction(1, 2)),
        StageRate("lane chain stage", "row-map-alu", 0, Fraction(1, 7), binding=True),
        StageRate("lane terminal", "field-sum-aggregation", 0, Fraction(1, 2)),
        StageRate("lane terminal", "field-sum-aggregation", 1, Fraction(1, 2)),
    )

    # a tenth of the rows reaching the map stage moves the binding to the
    # other lane's terminal; the stages still report their declared floors
    filtered = throughput_breakdown(broadcast, stage_pass_fractions={0: (Fraction(1, 10), Fraction(1, 10))})
    assert filtered.rows_per_cycle == Fraction(1, 2)
    assert filtered.binding == StageRate("lane terminal", "field-sum-aggregation", 1, Fraction(1, 2), binding=True)
    assert filtered.stages[1].rows_per_cycle == Fraction(1, 7)

    dispatched = ScanCompositionSpec(
        name="t",
        lanes=(plain,) * 4,
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4}),
        front_unpack=CoreSpec(core="row-unpack"),
    )
    breakdown = throughput_breakdown(dispatched)
    assert [(stage.role, stage.rows_per_cycle) for stage in breakdown.stages[:3]] == [
        ("reader", Fraction(1)),
        ("front unpacker", Fraction(1, 2)),
        ("partitioner", Fraction(1, 2)),
    ]
    assert breakdown.binding.role == "partitioner"
    assert sum(stage.binding for stage in breakdown.stages) == 1

    # two half-rate lanes sum to the wide dispatcher's one row per cycle: the
    # tie goes to the dispatcher, whose own rate is the result
    wide = ScanCompositionSpec(
        name="t",
        lanes=(plain,) * 2,
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 2, "IN_WIDTH": 512}),
        data_width=512,
    )
    breakdown = throughput_breakdown(wide)
    assert breakdown.rows_per_cycle == Fraction(1)
    assert breakdown.binding == StageRate("partitioner", "key-mask-dispatcher", None, Fraction(1), binding=True)


def _record_dispatcher(record_words: int = 3) -> CoreSpec:
    """The dispatcher as it sits BEHIND a gearbox: its bus is one whole
    record wide, so it takes RECORD_INPUT rather than a row framing."""
    return CoreSpec(
        core="key-mask-dispatcher",
        params={"RECORD_INPUT": 1, "RECORD_WORDS": record_words, "IN_WIDTH": record_words * 64, "NUM_PARTITIONS": 4},
    )


def _front_gearbox(record_words: int = 3) -> CoreSpec:
    return CoreSpec(core="record-gearbox", params={"IN_WIDTH": 512, "RECORD_WORDS": record_words})


def test_returning_records_prices_the_writer_and_shared_mux() -> None:
    from fractions import Fraction

    from dau_core.composition import throughput_breakdown

    lane = LaneSpec(cores=(CoreSpec(core="record-terminal", params={"RECORD_WORDS": 4}),))
    single = ScanCompositionSpec(name="copy", lanes=(lane,))
    one = throughput_breakdown(single)
    assert one.binding.core == "axi-record-writer"
    assert one.rows_per_cycle == Fraction(1, 9)
    assert throughput_breakdown(single.replace(burst_beats=16)).rows_per_cycle < one.rows_per_cycle
    with pytest.raises(CompositionError, match="burst_beats"):
        single.replace(burst_beats=0)

    # The dispatcher divides records among writers. The mux estimate
    # assumes the shared 64-bit write port always has a burst ready.
    split = ScanCompositionSpec(name="split", lanes=(lane,) * 4, data_width=512, partitioner=_record_dispatcher(4), front_gearbox=_front_gearbox(4))
    shared = throughput_breakdown(split)
    assert shared.binding.core == "axi-write-mux"
    assert shared.rows_per_cycle == Fraction(1, 5)
    assert throughput_breakdown(split, stage_pass_fractions=dict.fromkeys(range(4), (Fraction(1, 2),))).rows_per_cycle == Fraction(2, 5)

    # A broadcast or a split inside a lane writes two copies of each record.
    for lanes in ((lane, lane), (LaneSpec(cores=(), branches=(lane, lane)),)):
        copies = throughput_breakdown(ScanCompositionSpec(name="copies", lanes=lanes))
        assert copies.binding.core == "axi-write-mux"
        assert copies.rows_per_cycle == Fraction(1, 10)


def test_record_output_only_costs_the_rows_that_reach_the_writer() -> None:
    from fractions import Fraction

    from dau_core.composition import throughput_breakdown

    lane = LaneSpec(cores=(CoreSpec(core="row-predicate-filter"), CoreSpec(core="record-terminal", params={"RECORD_WORDS": 2})))
    scan = ScanCompositionSpec(name="filtered", lanes=(lane,))
    assert throughput_breakdown(scan).rows_per_cycle == Fraction(2, 9)
    for surviving in (Fraction(0), Fraction(1, 10)):
        assert throughput_breakdown(scan, stage_pass_fractions={0: (Fraction(1), surviving)}).rows_per_cycle == Fraction(1, 2)
    assert throughput_breakdown(scan.replace(stream_job="bram-stream-job")).rows_per_cycle == Fraction(1, 2)


def test_front_gearbox_reaches_core_names_and_resources() -> None:
    """The gearbox must appear in core_names: that tuple is what stages the
    HDL a build compiles, so a gearbox missing from it is instantiated by
    the generated top and never handed to the toolchain — the design
    black-boxes at synthesis."""
    spec = ScanCompositionSpec(
        name="geared-scan", lanes=sorted_scan_spec().lanes, data_width=512, partitioner=_record_dispatcher(), front_gearbox=_front_gearbox()
    )
    assert "record-gearbox" in spec.core_names()
    priced = _priced(spec)
    without = _priced(ScanCompositionSpec(name="geared-scan", lanes=sorted_scan_spec().lanes, data_width=512, partitioner=_record_dispatcher()))
    assert priced.lut - without.lut == _core_lut("record-gearbox")


def test_a_geared_design_does_not_share_a_hash_with_an_ungeared_one() -> None:
    """The spec hash keys the design cache. If the gearbox were invisible to
    the canonical form, a cached ungeared bitstream would be handed back for
    a geared design and silently run the wrong front."""
    from dau_core.composition import spec_hash

    lanes = sorted_scan_spec().lanes
    geared = ScanCompositionSpec(name="scan", lanes=lanes, data_width=512, partitioner=_record_dispatcher(), front_gearbox=_front_gearbox())
    plain = ScanCompositionSpec(name="scan", lanes=lanes, data_width=512, partitioner=_record_dispatcher())
    assert spec_hash(geared) != spec_hash(plain)
    # and the record size is part of that identity: a 3-word and a 4-word
    # gearbox are different hardware
    assert spec_hash(geared) != spec_hash(
        ScanCompositionSpec(name="scan", lanes=lanes, data_width=512, partitioner=_record_dispatcher(4), front_gearbox=_front_gearbox(4))
    )


def test_the_gearbox_is_charged_as_the_front_delivery_it_is() -> None:
    """A GUARANTEED floor has to charge the stage that produces the rows.

    The gearbox was validated by five walkers and priced by none: absent
    from this function, a geared composition took the quad-row delivery of
    data_width/128 -- 24-byte records charged as 16-byte ones -- and the
    gearbox's own one-record-per-cycle ceiling was never applied at all. At
    data_width=512 that reports 4 rows/cycle for a front that sustains 1.
    """
    from fractions import Fraction

    from dau_core.composition import throughput_rows_per_cycle

    lanes = sorted_scan_spec().lanes
    geared = ScanCompositionSpec(name="scan", lanes=lanes, data_width=512, partitioner=_record_dispatcher(), front_gearbox=_front_gearbox())

    rate = throughput_rows_per_cycle(geared)

    gearbox = core("record-gearbox")
    assert gearbox.ingest is not None
    gearbox_rate = gearbox.ingest.effective(dict(_front_gearbox().params), gearbox.parameters)
    assert rate <= gearbox_rate, "the front cannot deliver faster than the core that frames it"
    # and the reader's own record supply is charged at the RECORD size: 512
    # bits per cycle over 3-word (24-byte) records is 8/3, not 512/128 = 4
    assert rate <= Fraction(512, 64 * 3)


def test_a_wider_record_lowers_the_geared_delivery() -> None:
    """The record size is the DIVISOR of the reader's supply, so it has to
    move the answer -- a delivery term that ignores it is the shape that
    charged 24-byte records at the 16-byte quad-row rate."""
    from fractions import Fraction

    from dau_core.composition import throughput_rows_per_cycle

    # fast lanes behind the dispatcher, so the FRONT is what binds and this
    # measures delivery rather than consumption
    lanes = (LaneSpec(cores=(CoreSpec(core="field-sum-aggregation"),)),) * 4

    def geared(record_words: int) -> Fraction:
        # 128 bits per cycle over records of this size: under the gearbox's
        # own one-record-per-cycle ceiling, so the reader's supply binds
        spec = ScanCompositionSpec(
            name="scan",
            lanes=lanes,
            data_width=128,
            partitioner=_record_dispatcher(record_words),
            front_gearbox=CoreSpec(core="record-gearbox", params={"IN_WIDTH": 128, "RECORD_WORDS": record_words}),
        )
        return throughput_rows_per_cycle(spec)

    assert geared(3) == Fraction(128, 64 * 3)
    assert geared(8) == Fraction(128, 64 * 8)
    assert geared(8) < geared(3), "eight-word records take longer to deliver than three-word ones"


def test_a_gearbox_record_mismatch_is_detected() -> None:
    """`stream_shape_mismatches` exists to find exactly this, and the front
    stage it never looked at was the gearbox: a 3-word gearbox feeding a
    4-word dispatcher validated clean and the detector returned ()."""
    lanes = sorted_scan_spec().lanes

    def front_feed_notes(dispatcher_words: int) -> tuple[str, ...]:
        spec = ScanCompositionSpec(
            name="scan",
            lanes=lanes,
            data_width=512,
            partitioner=_record_dispatcher(dispatcher_words),
            front_gearbox=_front_gearbox(3),
        )
        return tuple(note for note in stream_shape_mismatches(spec) if note.startswith("front feed"))

    assert front_feed_notes(3) == ()

    notes = front_feed_notes(4)

    assert len(notes) == 1 and "record-gearbox" in notes[0], notes


def test_front_gearbox_refuses_a_narrow_feed_and_a_rival_front() -> None:
    lanes = bar_noc_spec().lanes
    with pytest.raises(CompositionError, match="requires data_width > 64"):
        ScanCompositionSpec(name="scan", lanes=lanes, front_gearbox=_front_gearbox())
    with pytest.raises(CompositionError, match="does not declare role 'front-gearbox'"):
        ScanCompositionSpec(
            name="scan",
            lanes=lanes,
            data_width=512,
            partitioner=_record_dispatcher(),
            front_gearbox=CoreSpec(core="row-unpack", config=dict(_FRONT_UNPACK_CONFIG)),
        )


def _stream_job_spec(job: str = "bram-stream-job", core_name: str = "bar-aggregation") -> ScanCompositionSpec:
    return ScanCompositionSpec(name="stream", stream_job=job, lanes=(LaneSpec(cores=(CoreSpec(core=core_name),)),))


def test_a_stream_job_composition_declares_its_own_infrastructure() -> None:
    """A stream job stages one core chain through its job core instead of
    reading bursts and fanning out. Until it could be declared, its cores
    reached the build as a hand-copied list — so nothing checked that the
    list still matched what the top instantiates."""
    spec = _stream_job_spec()
    assert spec.core_names() == ("bram-stream-job", "identity-registers", "bar-aggregation")
    assert _stream_job_spec("axi-stream-job").core_names()[0] == "axi-stream-job"
    # the scan shell's own infrastructure must not leak in
    assert "axi-burst-reader" not in spec.core_names()
    assert "stream-broadcast" not in spec.core_names()

    # and it is priced: a design that is not priced is a design whose LUT
    # budget is a guess
    priced = _priced(spec)
    assert priced.lut > 0


def test_a_stream_job_composition_refuses_scan_shaped_fields() -> None:
    """The stream job has no fan-out and no burst feed, so accepting a
    partitioner or a front stage would let a spec describe hardware the
    shell cannot build."""
    lanes = (LaneSpec(cores=(CoreSpec(core="bar-aggregation"),)),)
    with pytest.raises(CompositionError, match="no fan-out or front stage"):
        ScanCompositionSpec(name="s", stream_job="bram-stream-job", lanes=lanes, partitioner=_record_dispatcher())
    with pytest.raises(CompositionError, match="exactly one lane"):
        ScanCompositionSpec(name="s", stream_job="bram-stream-job", lanes=lanes * 2)
    with pytest.raises(CompositionError, match="stream_job must name a core with role"):
        ScanCompositionSpec(name="s", stream_job="not-a-job", lanes=lanes)
    # the handle table resolves an address for a burst reader the stream job
    # does not have, and its top decodes no handle aperture — a capacity here
    # would be silently dropped, which is the raw-address exposure the table
    # exists to close
    with pytest.raises(CompositionError, match="no burst reader to resolve a handle for"):
        ScanCompositionSpec(name="s", stream_job="bram-stream-job", lanes=lanes, handle_table_capacity=4)


def test_the_scan_shell_still_requires_a_lane_counter() -> None:
    """The count_port waiver is the STREAM job's, not a general relaxation:
    the scan shell's record writer sizes its write-out from that port."""
    countless = (LaneSpec(cores=(CoreSpec(core="record-batch-aggregation"),)),)
    # fine in a stream job, which stages records through its job core
    assert ScanCompositionSpec(name="s", stream_job="bram-stream-job", lanes=countless).core_names()
    with pytest.raises(CompositionError, match="does not expose a status counter"):
        ScanCompositionSpec(name="s", lanes=countless)


def test_addr_width_is_32_or_64_only() -> None:
    """A job master of some intermediate width is not hardware anyone builds,
    and permitting it would mean carrying padding logic through every
    register slice for a shape with nothing behind it: the AXI-Lite read
    path zero-extends cleanly at exactly 32 and 64 and needs an explicit
    pad at anything else."""
    lanes = bar_noc_spec().lanes
    for width in (32, 64):
        assert ScanCompositionSpec(name="scan", lanes=lanes, addr_width=width).addr_width == width
    for width in (16, 40, 48, 63, 128):
        with pytest.raises(CompositionError, match="addr_width must be 32 or 64"):
            ScanCompositionSpec(name="scan", lanes=lanes, addr_width=width)


def test_a_packed_front_can_feed_a_wide_lane() -> None:
    """The packed feed and the wide lane compose.

    Each is silicon-proven alone and they were mutually exclusive: the wide
    lane read whole quad rows straight from the reader, so it burned 16
    bytes of DDR per row, and the next SLOTS doubling would have demanded
    19.2 GB/s from a 12.8 GB/s DDR3. Packed, the same lane demands 9.6.

    Two widths are in play and they are NOT the same number. ``data_width``
    is the READ width -- SLOTS packed 64-bit rows per beat -- while the lane
    downstream of the unpacker sees SLOTS whole 128-bit quad rows. Note the
    consequence: an unpacked SLOTS=8 lane would need data_width=1024, which
    is not a legal tier, so packing is what puts eight slots in reach at all.
    """
    chain = (CoreSpec(core="wide-row-predicate-filter", params={"SLOTS": 8}),)
    lane = LaneSpec(
        cores=(
            *chain,
            CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 8}),
        )
    )
    front = CoreSpec(core="row-unpack", params={"OUT_WIDTH": 1024})
    spec = ScanCompositionSpec(name="packed-wide", lanes=(lane,), front_unpack=front, data_width=512)
    assert spec.data_width == 512  # the PACKED read: 8 rows x 64 bits

    # the front must emit exactly what the lane consumes
    with pytest.raises(CompositionError, match="emits 512-bit beats"):
        ScanCompositionSpec(
            name="mismatch",
            lanes=(lane,),
            front_unpack=CoreSpec(core="row-unpack", params={"OUT_WIDTH": 512}),
            data_width=512,
        )
    # and data_width still describes the packed read, not the quad-row side
    with pytest.raises(CompositionError, match="reads SLOTS packed 64-bit rows"):
        ScanCompositionSpec(name="bad-read", lanes=(lane,), front_unpack=front, data_width=256)


def test_a_packed_wide_feed_rates_at_the_unpacker_not_at_one_row() -> None:
    """The packed feed's ceiling is the READER's packed-row supply, which is
    data_width/64, not a flat one row per cycle.

    The flat cap read the packed path as "one 8-byte row per 64-bit beat",
    true only while data_width was 64. A packed WIDE feed hands the unpacker
    data_width/64 packed rows per beat, and capping at 1 under-reported the
    silicon-measured eight-slot lane by 8x -- the design would have been
    priced as no faster than the build it replaced.
    """
    from fractions import Fraction

    from dau_core.composition import CoreSpec, LaneSpec, ScanCompositionSpec, throughput_rows_per_cycle

    chain = (CoreSpec(core="wide-row-predicate-filter", params={"SLOTS": 8}),)
    lane = LaneSpec(
        cores=(
            *chain,
            CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 8}),
        )
    )
    spec = ScanCompositionSpec(
        name="packed-wide",
        lanes=(lane,),
        front_unpack=CoreSpec(core="row-unpack", params={"OUT_WIDTH": 1024}),
        data_width=512,
    )
    assert throughput_rows_per_cycle(spec) == Fraction(8)

    # the classic 64-bit packed path is unchanged: one packed row per beat
    narrow_lane = LaneSpec(cores=(CoreSpec(core="field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}),))
    narrow = ScanCompositionSpec(
        name="packed-narrow",
        lanes=(narrow_lane,) * 4,
        partitioner=CoreSpec(core="key-mask-dispatcher", params={"NUM_PARTITIONS": 4}),
        front_unpack=CoreSpec(core="row-unpack"),
    )
    assert throughput_rows_per_cycle(narrow) == Fraction(1, 2)


def test_shell_infrastructure_is_selected_by_role_not_by_name() -> None:
    """Composition IS the registry: the shell cores a composition places are
    the ones declaring each infrastructure role, exactly one per role, and
    ``composition.py`` names none of them. The order the scan roles are
    placed in is pinned because ``core_names`` feeds the canonical hash."""
    import inspect

    from dau_core import composition
    from dau_core.cores import CoreRole
    from dau_core.registry import core_of_role

    source = inspect.getsource(composition)
    for name in (
        "axi-burst-reader",
        "stream-broadcast",
        "axi-record-writer",
        "axi-write-mux",
        "identity-registers",
        "record-gearbox",
        "bram-stream-job",
        "sort-engine",
    ):
        assert f'"{name}"' not in source, f"composition names {name!r} instead of asking the registry for its role"
    singletons = (
        CoreRole.SCAN_READER,
        CoreRole.SCAN_BROADCAST,
        CoreRole.SCAN_RECORD_WRITER,
        CoreRole.SCAN_WRITE_MUX,
        CoreRole.SHELL_REGISTERS,
        CoreRole.FRONT_GEARBOX,
    )
    for role in singletons:
        core_of_role(role)  # exactly one, or it raises
    names = bar_noc_spec().core_names()
    assert names[:5] == ("axi-burst-reader", "stream-broadcast", "axi-record-writer", "axi-write-mux", "identity-registers"), (
        "the scan shell's cores must enter core_names in this order: the canonical spec hash reads it"
    )


def test_a_stream_job_must_name_a_stream_job_shell() -> None:
    with pytest.raises(CompositionError, match="stream-job-shell"):
        ScanCompositionSpec(name="bad", stream_job="axi-burst-reader", lanes=(LaneSpec(cores=(_BAR,)),))


def _sort_spec(**overrides: Any) -> ScanCompositionSpec:
    fields: dict[str, Any] = {
        "name": "table-sort",
        "lanes": (),
        "data_width": 512,
        "handle_table_capacity": 4,
        "sort_engine": CoreSpec(core="sort-engine", params={"CAPACITY": 4096, "FAN_IN": 32}),
    }
    return ScanCompositionSpec(**{**fields, **overrides})


def test_a_sort_composition_places_the_engine_and_no_lanes() -> None:
    """A sort design is a spec with an engine and no lanes. Its cores are
    the engine (whose own cores follow through its dependencies) and the
    identity block, and it prices as the engine's measured point."""
    from dau_core.composition import canonical_spec_json, spec_from_canonical

    spec = _sort_spec()
    assert spec.core_names() == ("sort-engine", "identity-registers")
    assert not spec.is_wide_lane()
    assert stream_shape_mismatches(spec) == ()
    priced = _priced(spec)
    engine = core("sort-engine").resource_measurement(part=_PART, clock_ns=_CLOCK_NS, params={"CAPACITY": 4096, "FAN_IN": 32}).usable_envelope()
    assert priced.lut == engine.lut + _core_lut("identity-registers")
    assert priced.bram36 == engine.bram36
    assert spec_from_canonical(canonical_spec_json(spec)) == spec


def test_sort_passes_count_the_run_pass_and_each_merge() -> None:
    from dau_core.composition import sort_passes

    spec = _sort_spec()
    # one run: the run pass alone
    assert sort_passes(spec, 1) == 1
    assert sort_passes(spec, 4096) == 1
    # up to FAN_IN runs merge in one more pass
    assert sort_passes(spec, 4097) == 2
    assert sort_passes(spec, 4096 * 32) == 2
    assert sort_passes(spec, 4096 * 32 + 1) == 3
    assert sort_passes(spec, 4096 * 32 * 32) == 3
    assert sort_passes(spec, 6_001_215) == 4
    with pytest.raises(CompositionError, match="no sort engine"):
        sort_passes(bar_noc_spec(), 100)
    with pytest.raises(ValueError, match="positive"):
        sort_passes(spec, 0)


def test_a_sort_composition_refuses_what_its_top_cannot_place() -> None:
    with pytest.raises(CompositionError, match="alone"):
        _sort_spec(lanes=(LaneSpec(cores=(_BAR,)),))
    with pytest.raises(CompositionError, match="does not match"):
        _sort_spec(data_width=256)
    with pytest.raises(CompositionError, match="3 handles"):
        _sort_spec(handle_table_capacity=2)
    with pytest.raises(CompositionError, match="does not declare role 'sort-engine'"):
        _sort_spec(sort_engine=CoreSpec(core="streaming-merge-sorter"))
    with pytest.raises(CompositionError, match="power of two"):
        _sort_spec(sort_engine=CoreSpec(core="sort-engine", params={"CAPACITY": 3000}))
    with pytest.raises(CompositionError, match="stream_job"):
        _sort_spec(stream_job="bram-stream-job")
    with pytest.raises(CompositionError, match="at least one lane"):
        ScanCompositionSpec(name="empty", lanes=())


def test_a_sort_composition_has_no_ingest_rate() -> None:
    """Its job time is passes over the table, so the rate model refuses it
    and a planner asks ``sort_passes``."""
    from dau_core.composition import throughput_rows_per_cycle

    with pytest.raises(CompositionError, match="sort_passes"):
        throughput_rows_per_cycle(_sort_spec())


def _packed_two_query_spec(**fields) -> ScanCompositionSpec:
    """A filtered sum lane and a kept-groups lane behind one packed front,
    eight rows a beat: two queries' lanes in one design."""
    unpack = {f"cfg_field{i}_{name}": value for i in range(4) for name, value in (("offset", f"6'd{16 * i}"), ("width", "6'd16"), ("signed", "1'b0"))}
    filter_config = {f"cfg_{name}{i}": value for i in range(3) for name, value in (("field", "2'd0"), ("op", "3'd0"), ("constant", "32'd0"))}
    filter_config.update(cfg_op0="3'd6", cfg_constant0="32'd8766", cfg_combine01="2'd0", cfg_combine2="2'd0")
    return ScanCompositionSpec(
        name="two-queries",
        data_width=512,
        front_unpack=CoreSpec(core="row-unpack", config={**unpack, "cfg_layout": "2'd0", "cfg_bypass": "1'b0"}, params={"OUT_WIDTH": 1024}),
        lanes=(
            LaneSpec(
                cores=(
                    CoreSpec(core="wide-row-predicate-filter", config=filter_config, params={"SLOTS": 8}),
                    CoreSpec(core="wide-field-sum-aggregation", config={"cfg_field_mask": "4'b0010"}, params={"SLOTS": 8}),
                )
            ),
            LaneSpec(
                cores=(
                    CoreSpec(
                        core="wide-grouped-field-sum-aggregation",
                        config={"cfg_keep_op": "3'd5", "cfg_keep_constant": "64'd300", "cfg_keep_field": "3'd1", "cfg_field_mask": "4'b0010"},
                        params={"MAX_GROUPS": 1024, "SLOTS": 8},
                    ),
                )
            ),
        ),
        **fields,
    )


def _packed_membership_spec(*, bypass: str = "load_phase", key_space: int = 4096, loadless: bool = True, **fields) -> ScanCompositionSpec:
    """The packed two-query design with a third lane that keeps the rows
    whose key is in a loaded set. The front passes the LOAD image in
    bypass; ``loadless`` keeps the two lanes that load nothing."""
    plain = _packed_two_query_spec()
    front = plain.front_unpack
    assert front is not None
    member = LaneSpec(
        cores=(
            CoreSpec(
                core="wide-key-membership-filter",
                config={"cfg_load": "load_phase", "cfg_mode": "1'b0", "cfg_kind": "2'd1"},
                params={"SLOTS": 8, "KEY_SPACE": key_space},
            ),
            plain.lanes[0].cores[1],
        )
    )
    return ScanCompositionSpec(
        name="member",
        data_width=512,
        front_unpack=front.model_copy(update={"config": {**front.config, "cfg_bypass": bypass}}),
        lanes=(*(plain.lanes if loadless else ()), member),
        **fields,
    )


def test_a_packed_design_loads_an_image_through_a_bypassing_front() -> None:
    """A LOAD image is quad rows already, so the front unpacker passes it in
    bypass, and on a reconfigurable design a LOAD job enables only the lane
    it loads: the lanes beside it need no load core."""
    from dau_core.composition import config_registers

    spec = _packed_membership_spec(reconfigurable=True)
    registers = config_registers(spec)
    # the phase drives the load select and the bypass; a job sets the rest
    member = [register.port for register in registers if register.lane == 2 and register.core == 0]
    assert member == ["cfg_kind", "cfg_mode"]
    assert [register.port for register in registers if register.lane is None] == ["cfg_layout"]
    # with every lane loading, the design need not be reconfigurable
    _packed_membership_spec(loadless=False)

    with pytest.raises(CompositionError, match="must carry a load core in the chain of EVERY lane"):
        _packed_membership_spec()
    with pytest.raises(CompositionError, match="front unpacker must bind cfg_bypass to 'load_phase'"):
        _packed_membership_spec(bypass="1'b0", reconfigurable=True)
    with pytest.raises(CompositionError, match="'KEY_SPACE' must be a positive multiple of 1024"):
        _packed_membership_spec(key_space=4096 + 512, reconfigurable=True)
    plain = _packed_two_query_spec()
    assert plain.front_unpack is not None
    with pytest.raises(CompositionError, match="binds cfg_bypass to 'load_phase', but no lane loads an image"):
        ScanCompositionSpec(
            name="stray",
            data_width=512,
            front_unpack=plain.front_unpack.model_copy(update={"config": {**plain.front_unpack.config, "cfg_bypass": "load_phase"}}),
            lanes=plain.lanes,
        )
    with pytest.raises(CompositionError, match="binds 'cfg_layout' to the reserved 'load_phase' symbol; only cfg_bypass may"):
        ScanCompositionSpec(
            name="stray",
            data_width=512,
            front_unpack=plain.front_unpack.model_copy(update={"config": {**plain.front_unpack.config, "cfg_layout": "load_phase"}}),
            lanes=plain.lanes,
        )


def test_a_fixed_spec_has_no_config_registers() -> None:
    from dau_core.composition import config_registers

    assert config_registers(_packed_two_query_spec()) == ()


@pytest.fixture
def keyed_core():
    """A row stage whose two key ports a job sets, registered as a copy of
    the row filter and dropped again afterwards."""
    from ccflow import ModelRegistry

    registry = ModelRegistry(name="vendor-tiles")
    ModelRegistry.root().add("vendor-tiles", registry)
    registry.add("vendor-keyed", core("row-predicate-filter").replace(name="vendor-keyed", job_config=("cfg_outer", "cfg_inner")))
    yield "vendor-keyed"
    ModelRegistry.root().remove("vendor-tiles")


def _keyed_spec(keyed: str, **config: str) -> ScanCompositionSpec:
    bound = {"cfg_op0": "3'd6", "cfg_inner": "256'd0", "cfg_outer": "40'd7", **config}
    terminal = CoreSpec(core="record-terminal", params={"RECORD_WORDS": 2})
    return ScanCompositionSpec(
        name="keyed", lanes=(LaneSpec(cores=(CoreSpec(core="row-predicate-filter"), CoreSpec(core=keyed, config=bound), terminal)),)
    )


def test_a_fixed_spec_has_a_register_for_each_port_a_lane_core_says_a_job_sets(keyed_core) -> None:
    """A fixed design keeps the values it is built with, except the ports a
    lane core declares a job sets: those are registers, reset to what the
    spec binds, and the rest of the core's ports stay wiring."""
    from dau_core.composition import canonical_spec_json, config_registers, spec_from_canonical
    from dau_core.registers import CONFIG_REGISTER_BASE

    spec = _keyed_spec(keyed_core)
    registers = config_registers(spec)
    # ports go by name, and a 256-bit port takes eight words
    assert [(register.lane, register.core, register.port, register.width, register.reset, register.offset) for register in registers] == [
        (0, 1, "cfg_inner", 256, 0, CONFIG_REGISTER_BASE),
        (0, 1, "cfg_outer", 40, 7, CONFIG_REGISTER_BASE + 32),
    ]
    inner, _ = registers
    assert inner.writes((1 << 255) | 5) == ((inner.offset, 5), *((inner.offset + 4 * word, 0) for word in range(1, 7)), (inner.offset + 28, 1 << 31))
    assert config_registers(spec_from_canonical(canonical_spec_json(spec))) == registers
    assert not spec.reconfigurable


def test_a_job_set_port_that_cannot_be_a_register_is_refused(keyed_core) -> None:
    from dau_core.composition import config_registers

    with pytest.raises(CompositionError, match=r"port 'cfg_inner' cannot be a config register: 'key' is not a sized unsigned literal"):
        config_registers(_keyed_spec(keyed_core, cfg_inner="key"))
    terminal = CoreSpec(core="record-terminal", params={"RECORD_WORDS": 2})
    with pytest.raises(CompositionError, match=r"core 'vendor-keyed' does not bind \['cfg_inner', 'cfg_outer'\], which a job sets"):
        config_registers(ScanCompositionSpec(name="unbound", lanes=(LaneSpec(cores=(CoreSpec(core=keyed_core), terminal)),)))
    keyed = CoreSpec(core=keyed_core, config={"cfg_inner": "256'd0", "cfg_outer": "256'd0"})
    split = ScanCompositionSpec(name="split", lanes=(LaneSpec(cores=(keyed,), branches=(LaneSpec(cores=(terminal,)),) * 2),), fused_chain=True)
    with pytest.raises(CompositionError, match="'vendor-keyed' sets ports for a job in a branched lane"):
        config_registers(split)


def test_a_reconfigurable_spec_has_a_register_for_each_config_port() -> None:
    from dau_core.composition import config_registers
    from dau_core.registers import CONFIG_REGISTER_BASE

    spec = _packed_two_query_spec(reconfigurable=True)
    registers = config_registers(spec)
    # the front unpack's layout choice, the filter's eleven ports and the two
    # sinks' one and four; the layouts and the bypass mode are built in
    assert len(registers) == 1 + 11 + 1 + 4
    assert not any(register.port.startswith(("cfg_bypass", "cfg_field0_offset")) for register in registers)
    assert registers[0].offset == CONFIG_REGISTER_BASE
    # the front comes first, under no lane; ports go by name within a core,
    # one word each
    assert [(register.lane, register.core, register.port, register.width, register.reset) for register in registers[:1]] == [
        (None, 0, "cfg_layout", 2, 0)
    ]
    assert [(register.lane, register.core, register.port) for register in registers[1:4]] == [
        (0, 0, "cfg_combine01"),
        (0, 0, "cfg_combine2"),
        (0, 0, "cfg_constant0"),
    ]
    constant = next(register for register in registers if register.port == "cfg_constant0")
    assert (constant.lane, constant.core, constant.width, constant.reset) == (0, 0, 32, 8766)
    # a 64-bit port takes two words, and the next register sits after both
    keep = next(register for register in registers if register.port == "cfg_keep_constant")
    assert (keep.lane, keep.core, keep.width, keep.reset, keep.words) == (1, 0, 64, 300, 2)
    after = registers[registers.index(keep) + 1]
    assert after.offset == keep.offset + 8
    assert keep.writes((7 << 32) | 5) == ((keep.offset, 5), (keep.offset + 4, 7))
    with pytest.raises(ValueError, match="does not fit"):
        constant.writes(1 << 32)
    offsets = [register.offset for register in registers]
    assert offsets == sorted(set(offsets))


def test_config_register_offsets_are_the_same_read_back_from_the_canonical_form() -> None:
    from dau_core.composition import canonical_spec_json, config_registers, spec_from_canonical

    # the kept-groups sink's ports are written out of name order above; the
    # canonical form sorts them, and a host reads the spec from that form
    spec = _packed_two_query_spec(reconfigurable=True)
    assert config_registers(spec_from_canonical(canonical_spec_json(spec))) == config_registers(spec)


def test_reconfigurable_changes_the_design_identity() -> None:
    from dau_core.composition import spec_hash

    assert spec_hash(_packed_two_query_spec(reconfigurable=True)) != spec_hash(_packed_two_query_spec())


def test_a_reconfigurable_spec_refuses_what_takes_no_config_register() -> None:
    fixed = _packed_two_query_spec()
    symbolic = fixed.lanes[0].cores[0].model_copy(update={"config": {**fixed.lanes[0].cores[0].config, "cfg_constant0": "threshold"}})
    with pytest.raises(CompositionError, match=r"port 'cfg_constant0' cannot be a config register: 'threshold' is not a sized unsigned literal"):
        ScanCompositionSpec(
            name="bad",
            data_width=512,
            front_unpack=fixed.front_unpack,
            lanes=(LaneSpec(cores=(symbolic, fixed.lanes[0].cores[1])),),
            reconfigurable=True,
        )
    with pytest.raises(CompositionError, match="cannot place a sort design"):
        _sort_spec(reconfigurable=True)
    # the front's layout choice needs a value to reset to
    front = fixed.front_unpack
    assert front is not None
    unbound = front.model_copy(update={"config": {port: value for port, value in front.config.items() if port != "cfg_layout"}})
    with pytest.raises(CompositionError, match=r"does not bind \['cfg_layout'\], which a job sets"):
        ScanCompositionSpec(name="bad", data_width=512, front_unpack=unbound, lanes=fixed.lanes, reconfigurable=True)


def test_sized_literal_reads_width_and_value() -> None:
    from dau_core.composition import sized_literal

    assert sized_literal("32'd8766") == (32, 8766)
    assert sized_literal("4'b0010") == (4, 2)
    assert sized_literal("8'hFF") == (8, 255)
    for bad in ("8766", "2'd4", "32'sd5", "load_phase"):
        with pytest.raises(CompositionError):
            sized_literal(bad)
