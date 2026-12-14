from __future__ import annotations

from pathlib import Path

import pytest
from pydantic import ValidationError

from dau_core import hdl
from dau_core.cores import (
    ContractKind,
    CoreDefinition,
    CoreKind,
    ParameterSpec,
    ResourceEnvelope,
    ResourceMeasurement,
    TimingStatus,
    TimingViolationError,
    UnmeasuredResourceError,
    render_root,
)
from dau_core.registry import (
    UnknownCoreError,
    core,
    core_for_module,
    cores_of_kind,
    loaded_cores,
    sources_for,
)

# dau-core's own cores, which is what `source_package`'s default names. The
# registry is open: a third party ships cores by composing their own hydra
# config into `/dau-core`, and `loaded_cores()` then returns theirs beside
# ours. Every guard below that asserts an EXACT set -- the HDL directory
# listing, the descriptor-tagged operators, the envelope-free cores, the
# scalar-envelope holdouts -- is a statement about OUR palette, and would
# otherwise report an installed vendor core as drift in this suite. Scoping
# them here is what makes the seam usable: a vendor can install cores without
# failing our tests, and we still hold our own palette to the exact standard.
OWN_PACKAGE = "dau_core.hdl"
HDL_SUFFIXES = (".sv", ".v")


def own_cores() -> tuple:
    return tuple(d for d in loaded_cores().values() if d.source_package == OWN_PACKAGE)


def committed_hdl(hdl_dir: Path) -> set[str] | None:
    """The HDL git CARRIES under ``hdl_dir``, as paths relative to it, or
    None when there is no repository to ask.

    Committedness is a git fact, and only git can answer it. A directory
    listing cannot: the suite renders every generated core into the render
    root on each run (``conftest._render_generated_cores``), so a rendered
    file being PRESENT there is the normal state and says nothing about
    whether someone checked it in. Absent a repository -- an installed
    distribution -- nothing is committed and there is nothing to check.
    """
    import subprocess

    try:
        listed = subprocess.run(
            ["git", "-C", str(hdl_dir), "ls-files", "--", "."],
            capture_output=True,
            check=True,
            text=True,
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return {line for line in listed.splitlines() if line.endswith(HDL_SUFFIXES)}


def test_every_hdl_file_belongs_to_exactly_one_core() -> None:
    """Checked-in HDL and registry entries match exactly, in both directions.

    A GENERATED core is excluded because it has no checked-in file by
    definition -- and asserted to have none, which is the same guard from the
    other side: a generated core with a file beside the entry means someone
    committed rendered output, and whichever of the two is stale will be the
    one that gets synthesized.

    The reach is the whole package, not one directory listing. Listing
    ``hdl/`` alone left the render root -- a SUBDIRECTORY of it -- outside
    this guard entirely, and three rendered cores sat committed there until a
    rename made their filenames disagree with their contents. So the walk
    descends, and the committed set comes from git: a rendered file being
    present in the render root is the normal working state (the suite renders
    there on every run), and what distinguishes that from the mistake is
    whether it was checked in.
    """
    hdl_dir = Path(str(hdl.__path__[0]))
    rendered_root = render_root(OWN_PACKAGE)
    hdl_files = {path.name for path in hdl_dir.iterdir() if path.suffix in HDL_SUFFIXES}

    generated = {d.source for d in own_cores() if d.generator is not None}
    committed_generated = generated & hdl_files
    assert not committed_generated, (
        f"rendered output is committed beside the registry: {sorted(committed_generated)}. "
        "A generated core renders from its operating point; a file here would shadow it"
    )

    registry_files = [d.source for d in own_cores() if d.generator is None]
    assert sorted(registry_files) == sorted(set(registry_files)), "duplicate source in registry"
    assert set(registry_files) == hdl_files, f"registry/hdl drift: missing {hdl_files - set(registry_files)}, stale {set(registry_files) - hdl_files}"

    stray = sorted(
        path.relative_to(hdl_dir).as_posix()
        for path in hdl_dir.rglob("*")
        if path.suffix in HDL_SUFFIXES and path.parent not in (hdl_dir, rendered_root)
    )
    assert not stray, (
        f"HDL lives in a subdirectory no core reads from: {stray}. Every checked-in core sits beside the "
        f"registry entry naming it, and the only subdirectory any core resolves through is the render root ({rendered_root.name}/)"
    )

    committed = committed_hdl(hdl_dir)
    if committed is not None:
        assert committed == set(registry_files), (
            f"committed HDL is not the registry's checked-in sources: extra {sorted(committed - set(registry_files))}, "
            f"missing {sorted(set(registry_files) - committed)}. Rendered output committed anywhere under "
            f"{hdl_dir.name}/ is a second copy of a core only its operating point defines, and whichever copy is stale is the one that gets synthesized"
        )


def test_all_source_paths_exist() -> None:
    for definition in loaded_cores().values():
        if definition.generator is not None:
            continue  # refuses until rendered; covered by test_generated_cores
        assert definition.source_path().is_file(), definition.name


def test_goldens_resolve_to_callables() -> None:
    for definition in loaded_cores().values():
        if definition.golden is not None:
            assert callable(definition.golden_callable()), definition.name


def test_benches_are_importable_modules() -> None:
    from importlib import import_module

    for definition in loaded_cores().values():
        if definition.bench is not None:
            import_module(definition.bench)


def test_every_operator_has_a_golden() -> None:
    for definition in cores_of_kind(CoreKind.OPERATOR):
        assert definition.golden is not None, f"operator {definition.name} has no golden"


def test_every_selectable_operator_declares_its_ingest_rate() -> None:
    """Ingest rate is core PUBLIC INTERFACE (the scheduler rate-matches
    opaque cores from the registry declaration alone): every stream operator
    declares it. The floor is the composed 1-row/2-cycle
    lane rate; only silicon-proven faster cores declare 1/1."""
    from fractions import Fraction

    full_rate = set()
    for definition in cores_of_kind(CoreKind.OPERATOR):
        assert definition.ingest is not None, f"operator {definition.name} declares no ingest rate"
        assert definition.ingest.rows_per_cycle <= Fraction(1, 1), f"{definition.name}: >1 row/cycle needs multi-row silicon proof"
        if definition.ingest.rows_per_cycle == Fraction(1, 1):
            full_rate.add(definition.name)
    # the proven-faster set is pinned: a new full-rate claim is a deliberate,
    # measured upgrade, not a copy-paste default. The wide-lane cores are
    # 1/1 PER SLOT by construction (scales_with_param carries the multi-row
    # claim; their cocotb benches prove one beat per cycle).
    # row-unpack left this set when silicon proved its MULTI-row rate:
    # it declares 1/128 row per cycle scaled by OUT_WIDTH, which is 1/2 at the
    # 64-bit framing and 8 at 1024. The multi-row claim rides the scaling
    # parameter exactly as the wide-lane cores' does, so the declared figure is
    # below 1/1 rather than at it.
    assert full_rate == {
        # a straight-line arithmetic pipeline with no state and no record
        # framing: one word in, one beat out, no reason to be slower. The
        # cocotb-free evidence is the core's own verilator run -- 4096 rows in
        # 4128 cycles with the output always ready.
        "datetime-format",
        "key-mask-dispatcher",
        # the merge cascade's FIFOs are sized so no stage holds its input;
        # its bench measures one row per cycle over descending keys
        "streaming-merge-sorter",
        "stride-distributor",
        # every slot has a read port of its own: SLOTS lookups a cycle
        "wide-key-membership-filter",
        "wide-row-predicate-filter",
        "wide-row-predicate-select",
        "wide-row-map-alu",
        "wide-field-sum-aggregation",
        "wide-group-table-sum",
        "wide-grouped-field-sum-aggregation",
        "wide-streaming-top-k",
        "record-gearbox",
        # a free-running pipeline behind an output FIFO sized for the rows in
        # flight; the bench measures one row per cycle at every variant
        "tree-ensemble",
        "tree-ensemble-d4",
        "tree-ensemble-baked",
        "tree-ensemble-baked-d4",
    }
    # a rate that scales with a module parameter must name a declared one
    for definition in cores_of_kind(CoreKind.OPERATOR):
        if definition.ingest is not None and definition.ingest.scales_with_param is not None:
            assert definition.ingest.scales_with_param in definition.parameters, definition.name


def test_wide_combinational_cores_declare_pipeline_depth_without_changing_ingest() -> None:
    for name in ("wide-row-predicate-filter", "wide-row-map-alu"):
        definition = core(name)
        depth = definition.parameters["PIPELINE_DEPTH"]
        assert (depth.default, depth.minimum, depth.maximum) == (3, 1, 8)
        assert definition.ingest is not None
        assert (definition.ingest.rows, definition.ingest.per_cycles) == (1, 1)
        assert definition.ingest.scales_with_param == "SLOTS"


def test_every_selectable_operator_declares_its_contract_kind() -> None:
    """A new core declares its stream contract in the registry — contract
    tests select validators from this tag, never from test-local exemption
    sets."""
    for definition in cores_of_kind(CoreKind.OPERATOR):
        assert definition.contract_kind is not None, f"operator {definition.name} declares no contract_kind"
    # the one descriptor-driven core is registry data, not a test special case;
    # pinned as a set: no Arrow-lite validator exists yet, so a newly
    # descriptor-tagged operator would skip conformance — confirm intent here
    descriptor = {d.name for d in own_cores() if d.kind is CoreKind.OPERATOR and d.contract_kind is ContractKind.ARROW_LITE_DESCRIPTOR}
    assert descriptor == {"stream-aggregation"}, "descriptor-tagged operator set changed — confirm intent"
    # only operators declare a stream contract
    for definition in loaded_cores().values():
        if definition.kind is not CoreKind.OPERATOR:
            assert definition.contract_kind is None, definition.name


def test_every_selectable_operator_declares_its_record_words() -> None:
    for definition in cores_of_kind(CoreKind.OPERATOR):
        assert definition.record_words is not None or definition.record_words_param is not None, definition.name
        assert definition.effective_record_words({}) >= 1


def test_max_result_words_follow_the_declared_record_count() -> None:
    # one close-out record, at its widest: four sums and the count
    assert core("field-sum-aggregation").max_result_words({}) == 5
    assert core("wide-field-sum-aggregation").max_result_words({}) == 5
    # one record per group (group code, four sums, count), by GROUP_BITS
    table = core("wide-group-table-sum")
    assert table.max_result_words({}) == (1 << table.parameters["GROUP_BITS"].default) * 6
    assert table.max_result_words({"GROUP_BITS": 10}) == 1024 * 6
    # K rows of two words
    top_k = core("streaming-top-k")
    assert top_k.max_result_words({}) == top_k.parameters["K"].default * 2
    assert top_k.max_result_words({"K": 128}) == 256
    # a core that declares no record count has no bound
    assert core("grouped-field-sum-aggregation").max_result_words({}) is None


def test_result_bound_declarations_are_checked() -> None:
    table = core("wide-group-table-sum")
    with pytest.raises(ValueError, match="declares its output record count more than one way"):
        CoreDefinition.model_validate({**table.model_dump(), "output_records": 1})
    with pytest.raises(ValueError, match="declares its output record count more than one way"):
        CoreDefinition.model_validate({**table.model_dump(), "output_records_param": "GROUP_BITS"})
    with pytest.raises(ValueError, match="output record count follows undeclared parameter"):
        CoreDefinition.model_validate({**core("streaming-top-k").model_dump(), "output_records_param": "MISSING"})
    with pytest.raises(ValueError, match="output record count follows undeclared parameter"):
        CoreDefinition.model_validate({**table.model_dump(), "output_records_log2_param": "MISSING"})
    with pytest.raises(ValueError, match="output_record_words_max"):
        CoreDefinition.model_validate({**core("streaming-dedup").model_dump(), "output_record_words_max": 2})


def test_parameterized_record_words_resolve_from_defaults_and_overrides() -> None:
    gather = core("int32-record-gather")
    assert gather.effective_record_words({}) == 4
    assert gather.effective_output_record_words({}) == 1
    assert gather.effective_record_words({"IN_WORDS": 7, "OUT_WORDS": 3}) == 7
    assert gather.effective_output_record_words({"IN_WORDS": 7, "OUT_WORDS": 3}) == 3
    # a fixed width beside the parameter: the parameter's words trail it
    bars = core("grouped-field-aggregation")
    assert (bars.effective_record_words({}), bars.effective_output_record_words({})) == (2, 11)
    assert (bars.effective_record_words({"SUM_FIELDS": 2}), bars.effective_output_record_words({"SUM_FIELDS": 2})) == (4, 13)
    bucket = core("time-bucket-key")
    assert (bucket.effective_record_words({}), bucket.effective_output_record_words({})) == (3, 2)
    assert (bucket.effective_record_words({"PAYLOAD_WORDS": 2}), bucket.effective_output_record_words({"PAYLOAD_WORDS": 2})) == (5, 4)

    feature = core("market-feature")
    assert feature.effective_output_record_words({}) == 7
    assert feature.effective_output_record_words({"OUTPUT_WORDS": 9}) == 9

    dispatcher = core("key-mask-dispatcher")
    assert dispatcher.effective_record_words({}) == 2
    assert dispatcher.effective_output_record_words({"RECORD_WORDS": 3}) == 3


def test_only_combinational_per_beat_cores_support_pipeline_depth() -> None:
    supported = {definition.name for definition in cores_of_kind(CoreKind.OPERATOR) if definition.supports_pipeline_depth}
    assert supported == {"wide-row-map-alu", "wide-row-predicate-filter", "wide-row-predicate-select"}


def test_sources_for_closes_dependencies_in_order() -> None:
    sources = sources_for("stream-aggregation")
    names = [path.name for path in sources]
    assert names == ["dau_aggregation_pkg.sv", "dau_stream_aggregation.sv"]

    # composing the NoC lane set resolves every block once
    lane = sources_for("axi-burst-reader", "stream-broadcast", "pair-key-filter", "bar-aggregation", "axi-record-writer", "axi-write-mux")
    assert len(lane) == len(set(lane)) == 6


def test_lookup_errors_are_typed() -> None:
    with pytest.raises(UnknownCoreError):
        core("no-such-core")
    with pytest.raises(UnknownCoreError):
        core_for_module("no_such_module")
    assert core_for_module("dau_bar_aggregation").name == "bar-aggregation"


def test_synthesizable_cores_carry_measured_envelopes() -> None:
    """Recorded operator/stream-infra envelopes are measured OOC values.

    EMPTY as of 2026-08-16: the stride distributor was the last operator
    carrying no envelope at all, and no design containing it could be
    priced. Asserted exactly, so a core shipped without a measurement fails
    here rather than surfacing as an unpriceable design later.
    """
    resource_free = {
        definition.name
        for definition in own_cores()
        if definition.kind in (CoreKind.OPERATOR, CoreKind.STREAM_INFRA) and definition.resources is None
    }
    assert resource_free == set(), (
        f"these cores carry no measured envelope, so nothing can price a design containing them: {sorted(resource_free)}. "
        "Measure them at (part, clock, params) via the synthesize-cores task"
    )
    for definition in own_cores():
        if definition.kind in (CoreKind.OPERATOR, CoreKind.STREAM_INFRA) and definition.resources is not None:
            assert definition.resources, definition.name
            assert all(point.lut > 0 for point in definition.resources), definition.name


# Cores whose NAME still carries a width. The rule the how-to teaches is
# that a width is a PARAMETER, never part of the identity, and a name that
# claims a width its parameters contradict has to be either renamed or kept
# in step forever -- the second never happens.
#
# Asserted EXACTLY, in both directions, for the same reason as the set
# above: a core renamed without shrinking this set fails here, and a NEW
# core shipped with a width in its name fails here. That is what makes a
# staged migration safe -- at every point the suite states how far it has
# got, so "the migration is complete" cannot be said while thirty remain.
#
# 43 as of 2026-08-16; 36 once the seven fixed-point and transcendental
# cores landed their rename, 31 once the five dau-core-only cores
# (scratchpad, keyed-state, session-gap, streaming-dedup and the stride
# distributor) landed theirs, 21 once the ten quad-row filter cores landed
# theirs, 9 once the twelve aggregation cores landed theirs, and 5 once the
# map/ALU family landed its own. It ends HERE, at 5 and NOT at 0: for the
# five REDESIGN cores below the width is a true statement about the contract,
# and replacing a true name with a false one is the exact failure this rule
# exists to prevent. Each of those five leaves when its redesign lands.
WIDTH_NAMED_CORES: frozenset[str] = frozenset(
    {
        # REDESIGN -- these five KEEP their names. The width is genuinely part
        # of the contract, so renaming would replace a true name with a false
        # one. Four consume TWO SAMPLES PER 64-BIT WORD, hardcoded in five
        # separate idioms; generalizing to N turns a 2-input select into a
        # popcount plus variable-rotate compaction network whose cost is
        # superlinear in N. They leave this set when that redesign lands, not
        # before.
        "int32-predicate-filter",
        "int32-map-alu",
        "int32-keyed-predicate-filter",
        "int32-keyed-map-alu",
        # and one config-ABI case: the selector config word encodes 32-bit
        # halves (bit 6 = low/high, bits [11:7] = shift), so other widths need
        # more selector bits -- a host-visible protocol change.
        "int32-record-gather",
    }
)


def test_the_width_named_cores_are_exactly_the_declared_ones() -> None:
    """The naming rule is that a width is a parameter, not an identity; this
    pins how much of the palette still contradicts it.

    Scoped to `own_cores()` for the same reason every exact-set guard here
    is: an installed third-party core with a width in its name is that
    vendor's business, not drift in our palette.
    """
    width_named = {definition.name for definition in own_cores() if definition.name.startswith("int32-")}
    renamed_but_still_listed = WIDTH_NAMED_CORES - width_named
    assert not renamed_but_still_listed, f"renamed -- remove from WIDTH_NAMED_CORES: {sorted(renamed_but_still_listed)}"
    newly_width_named = width_named - WIDTH_NAMED_CORES
    assert not newly_width_named, (
        f"these cores put a width in their identity: {sorted(newly_width_named)}. "
        "Name the core for what it computes and declare the width as a parameter"
    )


# Every name a canonical composition spec may currently spell, and therefore
# the ALPHABET of `canonical_spec_json`. Packages are excluded: they carry no
# instance and no spec can name one.
#
# This is the set the rename above walks, and pinning it is what makes a
# departure visible AT THE RENAME. A name that leaves the registry does not
# merely change a value in the canonical text -- it makes every recorded text
# spelling it unreadable, `spec_from_canonical` raising `UnknownCoreError` for
# a core nobody can look up. That surfaced months later, from the build
# manifest of a design that was flashed, resident and answering bit-exactly:
# a flywheel session handed that manifest would have scheduled a rebuild of
# hardware it was already running. The rename is not the defect; the silence
# is, and this is where the silence ends.
#
# ARRIVALS ARE FREE. A name that was never in the registry cannot appear in a
# text recorded against it, so a new core adds a line here and nothing else.
# DEPARTURES ARE NOT: a rename or a removal must bump SPEC_CANONICAL_VERSION
# in the SAME change, so recorded texts can be refused by version rather than
# by whatever the registry says about the first departed name a reader meets.
CANONICAL_PALETTE_VERSION = "13"
CANONICAL_PALETTE: frozenset[str] = frozenset(
    {
        "arrow-lite-stream-aggregation",
        "asof-backward",
        "axi-burst-reader",
        "axi-ram-sim",
        "axi-random-probe",
        "axi-record-writer",
        "axi-row-writer",
        "axi-run-reader",
        "axi-stream-job",
        "axi-write-mux",
        "bar-aggregation",
        "bitonic-sorter",
        "bram-stream-job",
        "broadcast-hash-join",
        "datetime-format",
        "field-sum-aggregation",
        "fixed-point-divide",
        "fixed-point-exp",
        "fixed-point-exp-light",
        "fixed-point-ln",
        "fixed-point-ln-light",
        "fixed-point-sqrt",
        "grid-sampled-variance",
        "grouped-aggregation",
        "grouped-field-aggregation",
        "grouped-field-sum-aggregation",
        "hash-grouped-aggregation",
        "identity-axil",
        "identity-registers",
        "int32-keyed-map-alu",
        "int32-keyed-predicate-filter",
        "int32-map-alu",
        "int32-predicate-filter",
        "int32-record-gather",
        "key-mask-dispatcher",
        "key-membership-filter",
        "keyed-state",
        "market-feature",
        "normal-cdf",
        "pair-key-filter",
        "range-partitioner",
        "record-batch-aggregation",
        "record-gearbox",
        "rolling-extremum",
        "rolling-moments",
        "row-map-alu",
        "row-predicate-filter",
        "row-unpack",
        "run-merge-tree",
        "scratchpad",
        "session-gap",
        "sort-engine",
        "stream-aggregation",
        "stream-broadcast",
        "streaming-dedup",
        "streaming-merge-sorter",
        "streaming-top-k",
        "stride-distributor",
        "time-bucket-key",
        "tree-ensemble",
        "tree-ensemble-baked",
        "tree-ensemble-baked-d4",
        "tree-ensemble-d4",
        "wide-field-sum-aggregation",
        "wide-group-table-sum",
        "wide-grouped-field-sum-aggregation",
        "wide-key-membership-filter",
        "wide-row-map-alu",
        "wide-row-predicate-filter",
        "wide-row-predicate-select",
        "wide-streaming-top-k",
    }
)


def test_the_canonical_palette_is_exactly_the_registered_names() -> None:
    """THE GUARD a rename has to pass. A name that leaves this set takes
    every recorded canonical spec that spells it with it.

    Scoped to `own_cores()` like every exact set here: a vendor's installed
    core is not in our canonical alphabet's history and cannot depart from
    it.

    There are exactly two honest ways past a DEPARTURE failure:

    1. Keep the name. A rename that buys nothing is not worth an identity
       boundary.
    2. Bump ``SPEC_CANONICAL_VERSION`` and ``CANONICAL_PALETTE_VERSION`` in
       the same change, so every text recorded under the old palette is
       refused by version instead of read against a registry that cannot
       resolve it. Designs already on silicon do not re-enter the design
       cache across that boundary -- their hash is stamped in a bitstream
       and the manifest recording it must not be rewritten -- so they are
       rebuilt once, deliberately, rather than mis-recognized forever.
    """
    registered = {definition.name for definition in own_cores() if definition.kind is not CoreKind.PACKAGE}
    departed = CANONICAL_PALETTE - registered
    assert not departed, (
        f"these names left the core palette: {sorted(departed)}. Every canonical spec text recorded against them is now "
        "unreadable, and the manifests carrying those texts are immutable records of built bitstreams. Bump "
        "SPEC_CANONICAL_VERSION (and CANONICAL_PALETTE_VERSION beside this set) in THIS change so those texts are refused "
        "by version rather than by an UnknownCoreError months from now"
    )
    arrived = registered - CANONICAL_PALETTE
    assert not arrived, (
        f"these names joined the core palette: {sorted(arrived)}. Add them here -- an arrival needs no version bump "
        "(a name the registry never carried cannot appear in a text recorded against it), but the set has to state the "
        "alphabet in full or a later departure from an unlisted name goes unnoticed"
    )


def test_the_canonical_palette_is_pinned_to_the_canonical_form_it_spells() -> None:
    """The other direction of the same coupling: a canonical-form bump that
    leaves this set alone has not said which palette the new version reads,
    and the departure message above would then name the wrong version."""
    from dau_core.composition import SPEC_CANONICAL_VERSION

    assert CANONICAL_PALETTE_VERSION == SPEC_CANONICAL_VERSION, (
        f"the pinned palette is version {CANONICAL_PALETTE_VERSION!r} but the canonical form is now "
        f"{SPEC_CANONICAL_VERSION!r}; restate the palette this version canonicalizes"
    )


def _measured(**overrides):
    """A core carrying one measurement point, built here rather than read from
    the registry: which cores are migrated is a migration detail, and a test
    of the lookup should not move when that changes."""
    point = {
        "part": "xc7k325tffg900-2",
        "clock_ns": 8.0,
        "params": {"SLOTS": 4, "PIPELINE_DEPTH": 3},
        "lut": 2763,
        "ff": 2351,
        "bram36": 0.0,
        "dsp": 16,
        "timing": "met",
        "wns_ns": 1.983,
    }
    point.update(overrides)
    return CoreDefinition.model_validate({**core("wide-row-map-alu").model_dump(), "resources": [point]})


def test_exact_resource_measurement_resolves_with_parameter_defaults() -> None:
    measurement = _measured().resource_measurement(part="xc7k325tffg900-2", clock_ns=8.0, params={})
    assert (measurement.lut, measurement.ff, measurement.dsp) == (2763, 2351, 16)
    assert measurement.params == {"SLOTS": 4, "PIPELINE_DEPTH": 3}
    assert measurement.timing is TimingStatus.MET
    assert measurement.wns_ns == 1.983


def test_resource_measurement_refuses_an_unmeasured_part() -> None:
    with pytest.raises(UnmeasuredResourceError, match="unmeasured part 'xcvu9p-flga2104-2L'"):
        _measured().resource_measurement(part="xcvu9p-flga2104-2L", clock_ns=8.0, params={})


def test_an_unclocked_measurement_answers_for_any_clock_and_records_no_timing() -> None:
    """A combinational core (identity-registers is one: a parameter ROM with
    no clock) has no timing to meet, so its point carries no timing status
    and prices a build at every clock."""
    point = ResourceMeasurement(part="xc7a200tfbg484-2", lut=46, ff=0, bram36=0.0, dsp=0)
    assert point.clock_ns is None and point.answers_clock(8.0) and point.answers_clock(6.667)
    assert point.usable_envelope().lut == 46
    with pytest.raises(ValidationError, match="unclocked"):
        ResourceMeasurement(part="xc7a200tfbg484-2", lut=46, ff=0, bram36=0.0, dsp=0, timing="met", wns_ns=0.0)
    with pytest.raises(ValidationError, match="must record timing"):
        ResourceMeasurement(part="xc7a200tfbg484-2", clock_ns=8.0, lut=46, ff=0, bram36=0.0, dsp=0)
    registers = core("identity-registers")
    assert registers.resource_measurement(part="xc7a200tfbg484-2", clock_ns=8.0, params={}).lut == 46
    assert registers.resource_measurement(part="xc7a200tfbg484-2", clock_ns=10.0, params={}).lut == 46
    assert registers.measured_from is not None


def test_every_registered_core_with_resources_carries_measurement_points() -> None:
    """There is one shape for a resource record. A scalar count with no
    part, clock or parameters cannot say which board it was measured on
    and no longer parses."""
    for definition in loaded_cores().values():
        assert definition.resources is None or isinstance(definition.resources, tuple), definition.name
    with pytest.raises(ValidationError):
        CoreDefinition(
            name="x", kind="shell-adapter", module="m", source="m.sv", description="d", resources={"lut": 1, "ff": 0, "bram36": 0.0, "dsp": 0}
        )


def test_normalize_follows_the_same_rule_as_violation() -> None:
    """A type spelling is only for a parameter declared element_type; a plain
    parameter takes an int and refuses a string the way violation() does."""
    from dau_core.cores import ParameterSpec

    plain = ParameterSpec(default=4)
    assert plain.normalize(8) == 8
    with pytest.raises(TypeError, match="only a parameter declared element_type"):
        plain.normalize("8")
    typed = ParameterSpec(default="int32", element_type=True)
    assert typed.normalize("int32") == 32 == typed.normalize(32)


def test_violated_measurement_is_retrievable_but_not_a_usable_envelope() -> None:
    violated = ResourceMeasurement(
        part="xc7k325tffg900-2",
        clock_ns=8.0,
        params={"SLOTS": 4, "PIPELINE_DEPTH": 3},
        lut=3226,
        ff=1563,
        bram36=0.0,
        dsp=16,
        timing=TimingStatus.VIOLATED,
        wns_ns=-1.383,
    )
    definition = CoreDefinition.model_validate(
        {
            **core("wide-row-map-alu").model_dump(),
            "resources": [violated],
        }
    )
    resolved = definition.resource_measurement(part="xc7k325tffg900-2", clock_ns=8.0, params={})
    assert resolved.timing is TimingStatus.VIOLATED
    assert resolved.wns_ns == -1.383
    with pytest.raises(TimingViolationError, match=r"violated timing \(WNS -1.383 ns\)"):
        resolved.usable_envelope()


def test_registry_is_hydra_composition_not_a_python_literal() -> None:
    """Composition IS the registry: cores load from dau-core's hydra config
    tree into the ccflow ModelRegistry at /dau-core/<name>. A parallel
    Python-literal core list is the anti-pattern this guards against."""
    import dau_core.cores as cores_module
    from dau_core.config import load_config

    assert not hasattr(cores_module, "CORES"), "parallel Python-literal registry reappeared"
    registry = load_config(overwrite=True)
    names = set(registry.models["dau-core"].models)
    own = {name for name, definition in loaded_cores().items() if definition.source_package == "dau_core.hdl"}
    assert names == own, "registry path view and accessor view drifted"
    assert "bar-aggregation" in names


def test_accessors_defer_to_a_composed_registry() -> None:
    """The composed registry is the source of truth: accessors read through
    to /dau-core (no snapshot cache), so a consumer's hydra overrides are
    visible and never clobbered by a default reload."""
    from dau_core.config import load_config

    try:
        load_config(["dau-core.bar-aggregation.description=OVERRIDDEN"], overwrite=True)
        assert core("bar-aggregation").description == "OVERRIDDEN"
    finally:
        load_config(overwrite=True)  # restore packaged defaults
    assert core("bar-aggregation").description != "OVERRIDDEN"


def test_silent_on_success_operator_set_is_pinned() -> None:
    """The status contract's two classes are registry truth: silent-on-success
    cores (chain-stage/partition legal) versus per-batch success close-out
    cores (terminal-core legal). Changing a core's class changes lane status
    semantics — confirm intent here."""
    silent = {d.name for d in cores_of_kind(CoreKind.OPERATOR) if not d.success_close_out and d.source_package == "dau_core.hdl"}
    assert silent == {
        "datetime-format",
        "fixed-point-ln-light",
        "rolling-extremum",
        "pair-key-filter",
        "range-partitioner",
        "key-mask-dispatcher",
        "stride-distributor",
        "row-predicate-filter",
        "row-map-alu",
        "fixed-point-sqrt",
        "fixed-point-divide",
        "fixed-point-exp",
        "normal-cdf",
        "fixed-point-exp-light",
        "fixed-point-ln",
        "key-membership-filter",
        "broadcast-hash-join",
        "row-unpack",
        "int32-record-gather",
        "time-bucket-key",
        "wide-key-membership-filter",
        "wide-row-predicate-filter",
        "wide-row-predicate-select",
        "wide-row-map-alu",
        "record-gearbox",
        "streaming-merge-sorter",
        "tree-ensemble",
        "tree-ensemble-d4",
        "tree-ensemble-baked",
        "tree-ensemble-baked-d4",
    }
    # the grouped multi-sum core emits many group records but exactly ONE
    # success close-out per batch (after the final group) — terminal-legal
    assert core("grouped-field-sum-aggregation").success_close_out


def test_dispatcher_rate_still_needs_record_aware_modeling() -> None:
    """The dispatcher's framing-shaped rate describes a 2-word record. Its
    64-bit front ingests one WORD per cycle, so an N-word record costs N
    cycles, while a wide framing delivers a whole record per beat-slot —
    two rules the current rate shapes cannot express together. Record shape
    is now declared for detection, but this pins the remaining rate-model gap
    so RECORD_WORDS != 2 is not silently treated as resolved."""
    definition = core("key-mask-dispatcher")
    assert definition.parameters["RECORD_WORDS"].default == 2
    assert definition.effective_record_words({"RECORD_WORDS": 3}) == 3
    assert definition.ingest is not None and definition.ingest.frames_on_param == "IN_WIDTH"
    # the rate declaration still ignores RECORD_WORDS — that is the gap
    narrow = definition.ingest.effective({"IN_WIDTH": 64}, definition.parameters)
    assert narrow == definition.ingest.effective({"IN_WIDTH": 64, "RECORD_WORDS": 3}, definition.parameters)


def test_authoritative_models_reject_impossible_values() -> None:
    # these models back the registry yaml and pricing; a negative LUT count or
    # a zero-length part string is a data-entry bug that must fail at load
    with pytest.raises(ValidationError):
        ResourceEnvelope(lut=-1, ff=0, bram36=0.0, dsp=0)
    with pytest.raises(ValidationError):
        ResourceMeasurement(part="", clock_ns=8.0, lut=1, ff=1, bram36=0.0, dsp=0, timing="met", wns_ns=0.1)
    with pytest.raises(ValidationError):
        ResourceMeasurement(part="xc7k325tffg900-2", clock_ns=0, lut=1, ff=1, bram36=0.0, dsp=0, timing="met", wns_ns=0.1)


def test_parameter_spec_rejects_incoherent_constraints() -> None:
    # the spec mirrors RTL elaboration guards; an incoherent spec would
    # reject every override, so it fails at registration instead
    with pytest.raises(ValidationError, match="minimum 8 exceeds maximum 4"):
        ParameterSpec(default=8, minimum=8, maximum=4)
    with pytest.raises(ValidationError, match="non-empty"):
        ParameterSpec(default=1, choices=())
    with pytest.raises(ValidationError, match="default 3 violates"):
        ParameterSpec(default=3, power_of_two=True)
    with pytest.raises(ValidationError, match="default 5 violates"):
        ParameterSpec(default=5, multiple_of=2)


def test_parameter_spec_violation_is_the_single_constraint_source() -> None:
    # composition wraps this with core context; the model owns the rule
    spec = ParameterSpec(default=64, multiple_of=64, maximum=4096)
    assert spec.violation(128) is None
    assert "multiple of 64" in (spec.violation(65) or "")
    assert ">= 2" in (ParameterSpec(default=2, minimum=2).violation(1) or "")
    choice = ParameterSpec(default=64, choices=(64, 128))
    assert choice.violation(64) is None
    assert "one of 64, 128" in (choice.violation(96) or "")


def test_an_element_type_parameter_accepts_a_width_or_a_spelling() -> None:
    """The two forms are the same declaration where they overlap, and the
    spelling reaches types a width never could."""
    spec = ParameterSpec(element_type=True, default="int32", choices=["int16", "int32", "int64"], minimum=8, maximum=64)

    # stored as the encoding, which for a plain signed integer IS the width --
    # so this declares exactly what `default: 32` always declared
    assert spec.default == 32
    assert spec.choices == (16, 32, 64)
    assert ParameterSpec(element_type=True, default=32).default == spec.default

    assert spec.violation("int16") is None
    assert spec.violation(16) is None  # the integer form still means int16
    assert spec.violation(64) is None

    # a type is matched WHOLE: q16.16 is 32 bits wide and is still not int32
    assert "got q16.16" in (spec.violation("q16.16") or "")
    assert "got float32" in (spec.violation("float32") or "")
    # and the message names types rather than printing their encodings
    assert "one of int16, int32, int64" in (spec.violation("float32") or "")


def test_an_element_type_parameter_bounds_the_width_not_the_encoding() -> None:
    """A registry bound mirrors an RTL guard about BITS. q16.16 encodes as
    4128 and is a 32-bit type; bounding the encoding would reject it for being
    a large number, which is a statement about nothing."""
    spec = ParameterSpec(element_type=True, default="int32", minimum=8, maximum=64)

    assert spec.violation("q16.16") is None
    assert spec.violation("float64") is None
    assert "must be <= 64" in (spec.violation("int128") or "")
    assert "must be >= 8" in (spec.violation(4) or "")


def test_an_element_type_spelling_is_refused_where_no_type_is_declared() -> None:
    """A size parameter takes a size. Silently reading "int32" as 32 on a
    capacity is the misreading the whole mechanism exists to prevent."""
    sized = ParameterSpec(default=1024)
    assert "only a parameter declared element_type" in (sized.violation("int32") or "")
    with pytest.raises(ValidationError):
        ParameterSpec(default="int32")


def test_an_element_type_default_must_name_a_type_the_spec_admits() -> None:
    with pytest.raises(ValidationError, match="names no element type"):
        ParameterSpec(element_type=True, default="int33x")
    with pytest.raises(ValidationError, match="default float32 violates"):
        ParameterSpec(element_type=True, default="float32", choices=["int32"])


def test_a_measurement_coordinate_may_name_the_type_it_was_measured_at() -> None:
    """The same point, written either way, is one point -- so migrating a
    registry entry to spellings cannot orphan an envelope that was measured
    before types existed."""
    spelled = ResourceMeasurement(
        part="xc7a200tfbg484-2", clock_ns=8.0, params={"FIELD_WIDTH": "int32"}, lut=704, ff=514, bram36=0.0, dsp=0, timing="met", wns_ns=0.873
    )
    assert spelled.params == {"FIELD_WIDTH": 32}

    definition = core("row-predicate-filter")
    measured = definition.resource_measurement(part="xc7a200tfbg484-2", clock_ns=8.0, params={"FIELD_WIDTH": 32})
    assert measured.lut == 704


def test_storage_intent_prices_against_declared_parameters() -> None:
    definition = CoreDefinition.model_validate(
        {
            **core("row-predicate-filter").model_dump(),
            "parameters": {"CAPACITY": {"default": 1024, "minimum": 1, "maximum": 16384}},
            # the borrowed core's points are keyed by ITS parameters (none);
            # declaring one here would leave them describing a shape that no
            # longer exists, which the model rightly refuses
            "resources": [],
            "storage_intent": [
                {"role": "arena", "access": "owned", "bytes_per_unit": 4, "scale_parameter": "CAPACITY", "tier_hint": "bram"},
            ],
        }
    )
    [(intent, cost)] = definition.storage_bytes({})
    assert (intent.role, cost) == ("arena", 4 * 1024)  # default CAPACITY
    [(_, cost)] = definition.storage_bytes({"CAPACITY": 4096})
    assert cost == 4 * 4096  # override prices


def test_storage_intent_refuses_an_undeclared_scale_parameter() -> None:
    with pytest.raises(ValidationError, match="scale_parameter 'MISSING'"):
        CoreDefinition.model_validate(
            {
                **core("row-predicate-filter").model_dump(),
                "storage_intent": [
                    {"role": "arena", "access": "owned", "bytes_per_unit": 4, "scale_parameter": "MISSING"},
                ],
            }
        )


def test_storage_intent_without_scale_is_a_fixed_cost() -> None:
    definition = CoreDefinition.model_validate(
        {
            **core("row-predicate-filter").model_dump(),
            "storage_intent": [{"role": "table", "access": "shared", "bytes_per_unit": 8192}],
        }
    )
    [(_, cost)] = definition.storage_bytes({})
    assert cost == 8192


def test_storage_bytes_refuses_illegal_scale_overrides() -> None:
    definition = core("scratchpad")
    with pytest.raises(ValueError, match="not an int"):
        definition.storage_bytes({"CAPACITY": "4096"})  # ty: ignore[invalid-argument-type]
    with pytest.raises(ValueError, match="not an int"):
        definition.storage_bytes({"CAPACITY": True})
    with pytest.raises(ValueError, match="CAPACITY"):
        definition.storage_bytes({"CAPACITY": -2})
    with pytest.raises(ValueError, match="<= 16384"):
        definition.storage_bytes({"CAPACITY": 32768})


def test_a_core_resolves_hdl_from_the_package_that_declares_it(tmp_path, monkeypatch) -> None:
    """A core contributed by another distribution finds its own HDL.

    The registry is a hydra search path, so any package joining it through
    the `hydra.lernaplugins` entry point can contribute cores. Their HDL
    used to be resolved under dau_core.hdl regardless, so a third-party
    core could be registered from anywhere but had to vendor its Verilog
    into this package. `source_package` is the seam.
    """
    import sys

    from dau_core.cores import CoreDefinition, CoreKind, IngestRate

    foreign = tmp_path / "vendor_cores" / "hdl"
    foreign.mkdir(parents=True)
    (foreign / "__init__.py").write_text("")
    (foreign / "vendor_widget.sv").write_text("module vendor_widget; endmodule\n")
    (tmp_path / "vendor_cores" / "__init__.py").write_text("")
    monkeypatch.syspath_prepend(str(tmp_path))

    definition = CoreDefinition(
        name="vendor-widget",
        kind=CoreKind.OPERATOR,
        module="vendor_widget",
        source="vendor_widget.sv",
        source_package="vendor_cores.hdl",
        description="A core from outside this package.",
        record_words=1,
        ingest=IngestRate(rows=1, per_cycles=2),
    )
    resolved = definition.source_path()
    assert resolved == foreign / "vendor_widget.sv"
    assert resolved.is_file()
    # and it is NOT resolved under dau_core's own tree
    from dau_core import hdl as dau_core_hdl

    assert Path(str(dau_core_hdl.__path__[0])) not in resolved.parents

    for module in [name for name in sys.modules if name.startswith("vendor_cores")]:
        del sys.modules[module]


def test_a_well_formed_vendor_core_does_not_trip_our_palette_guards(monkeypatch) -> None:
    """Installing a third-party core must not fail THIS suite.

    Four guards here assert an exact set over the whole registry -- the HDL
    directory listing, the descriptor-tagged operators, the envelope-free
    cores, and the scalar-envelope holdouts. Each is a statement about
    dau-core's own palette, and each read `loaded_cores()`, so a vendor core
    registered through the entry point showed up as drift in all four. A
    contributor's first experience of the platform was our test suite
    failing on their correct core.

    The line drawn is between those four and the universal-property guards
    (every operator has a golden, a contract kind, record words, a measured
    envelope). Those are contract requirements a well-formed core satisfies,
    so they stay registry-wide on purpose -- which is why the core below is
    built well-formed rather than minimal. It is the exact-set guards that
    fail even a perfect vendor core, and only those are scoped.
    """
    from dau_core.cores import IngestRate

    vendor = CoreDefinition(
        name="vendor-widget",
        kind=CoreKind.OPERATOR,
        module="vendor_widget",
        source="vendor_widget.sv",
        source_package="vendor_cores.hdl",
        description="A well-formed core from outside this package.",
        record_words=1,
        ingest=IngestRate(rows=1, per_cycles=2),
        contract_kind=ContractKind.ROW_STREAM,
        golden="dau_core.operators:filter_values",
        resources=[
            ResourceMeasurement(
                part="xc7k325t",
                clock_ns=8.0,
                lut=100,
                ff=100,
                bram36=0,
                dsp=0,
                timing=TimingStatus.MET,
                wns_ns=1.0,
            )
        ],
    )
    # Both bindings: this module imported the accessor by name, and
    # `cores_of_kind` reads the registry's own. Patching only one would leave
    # the vendor core invisible to half the guards and prove nothing.
    #
    # The module target is `sys.modules[__name__]` rather than a dotted
    # string. There is no `__init__.py` here, so pytest imports this file as
    # top-level `test_cores` while `"dau_core.tests.test_cores"` resolves
    # through the implicit namespace package to a SECOND copy -- patching
    # that one succeeds, changes nothing, and the test passes against
    # unscoped guards.
    import sys

    with_vendor = {**loaded_cores(), vendor.name: vendor}
    monkeypatch.setattr("dau_core.registry.loaded_cores", lambda: with_vendor)
    monkeypatch.setattr(sys.modules[__name__], "loaded_cores", lambda: with_vendor)

    assert vendor in cores_of_kind(CoreKind.OPERATOR), "the core must be visible to the guards"

    # The exact-set guards a vendor core reaches, which is the regression.
    # Each fails against an unscoped `own_cores()`: the vendor source is not
    # in our HDL directory, and its name is in neither the descriptor set nor
    # the envelope-free set.
    test_every_hdl_file_belongs_to_exactly_one_core()
    test_every_selectable_operator_declares_its_contract_kind()
    test_synthesizable_cores_carry_measured_envelopes()

    assert vendor not in own_cores(), "a vendor core must not count as ours"


def test_a_core_naming_an_uninstalled_hdl_package_refuses_clearly() -> None:
    """The failure names the missing distribution rather than surfacing an
    ImportError from inside a path resolution."""
    import pytest

    from dau_core.cores import CoreDefinition, CoreKind, IngestRate, UnknownCoreSourceError

    definition = CoreDefinition(
        name="absent-widget",
        kind=CoreKind.OPERATOR,
        module="absent_widget",
        source="absent_widget.sv",
        source_package="no_such_vendor.hdl",
        description="Declares a package nobody installed.",
        record_words=1,
        ingest=IngestRate(rows=1, per_cycles=2),
    )
    with pytest.raises(UnknownCoreSourceError, match="no_such_vendor.hdl"):
        definition.source_path()


def test_a_measured_point_matches_a_derived_clock_period() -> None:
    """A clock period is DERIVED (1000 / job_clock_mhz), so exact float
    equality is the wrong test.

    150 MHz gives 6.666666666666667 while a registry writes 6.66667: the same
    physical clock, and the lookup refused it as unmeasured while printing the
    point it had just rejected. Real clock tiers differ by more than a
    nanosecond, so a picosecond tolerance keeps the "never a neighboring
    point" guarantee intact while tolerating representation.
    """
    from dau_core.cores import CoreDefinition, IngestRate, ResourceMeasurement, TimingStatus, UnmeasuredResourceError

    definition = CoreDefinition(
        name="probe",
        kind=CoreKind.OPERATOR,
        module="dau_probe",
        source="dau_probe.sv",
        description="probe",
        golden="dau_core.operators:unpack_rows",
        ingest=IngestRate(rows=1, per_cycles=1),
        record_words=1,
        resources=(
            ResourceMeasurement(
                part="xc7k325tffg900-2",
                clock_ns=6.66667,
                params={},
                lut=1,
                ff=1,
                bram36=0.0,
                dsp=0,
                timing=TimingStatus.MET,
                wns_ns=0.1,
            ),
        ),
    )
    point = definition.resource_measurement(part="xc7k325tffg900-2", clock_ns=1000 / 150, params={})
    assert point.lut == 1

    # and a genuinely different tier still misses
    with pytest.raises(UnmeasuredResourceError):
        definition.resource_measurement(part="xc7k325tffg900-2", clock_ns=8.0, params={})


def test_an_unresolvable_hdl_source_says_so() -> None:
    """A declared source that does not resolve is a DECLARATION error.

    An out-of-tree core whose HDL directory is not an importable package
    resolves to a MultiplexedPath that prints the right path and does not
    exist, so the first symptom used to be a synthesis run against a missing
    file. The requirement -- an __init__.py beside the .sv files, so importlib
    can traverse the directory -- is stated in the error rather than left to
    be discovered.
    """
    from dau_core.cores import CoreDefinition, IngestRate, UnknownCoreSourceError

    definition = CoreDefinition(
        name="probe-missing-source",
        kind=CoreKind.OPERATOR,
        module="dau_probe_missing",
        source="dau_probe_missing.sv",
        description="probe",
        golden="dau_core.operators:unpack_rows",
        ingest=IngestRate(rows=1, per_cycles=1),
        record_words=1,
    )
    with pytest.raises(UnknownCoreSourceError, match="importable package"):
        definition.source_path()
