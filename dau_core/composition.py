"""Composition specs: shell datapaths described as data.

A scan composition is the one-scan-N-lanes shape proven by the broadcast
NoC shell: an AXI burst reader fans a row stream to N lanes, each an
optional partition filter feeding an operator core and a record writer
with its own output region. The spec names registry cores and their
config-port bindings; a generator walks it to emit the shell top, and
``estimated_resources`` sums the registry's measured envelopes — the
planner-facing cost of a design before it is built.

N=1 with no filter degenerates to the single-core DDR scan.

A sort composition is the other shape: no lanes, and a sort engine alone on
the memory read and write masters (``sort_engine``).
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from fractions import Fraction
from itertools import pairwise
from typing import Annotated

from pydantic import Field, StrictInt, model_validator

from .cores import ContractKind, CoreDefinition, CoreKind, CoreRole, LoadImageKind, ResourceEnvelope
from .element_types import ElementTypeError, element_code
from .models import CheckedModel, FrozenMapping, ReadOnly
from .operators import STREAM_WORD_BYTES, DispatchMode
from .registers import CONFIG_REGISTER_BASE, CONFIG_REGISTER_END
from .registry import core, core_of_role, cores_of_role, loaded_cores

# THE SHELL INFRASTRUCTURE a composition sits in is selected by ROLE, not by
# name (see ``CoreRole``): the DDR scan shell reads bursts and fans out to
# lanes; the stream-job shells hand a single core chain its rows from
# staging BRAM (or straight off AXI) and take the records back the same way.
# They are different infrastructure, not different core graphs, so the shape
# is one field (``stream_job``) rather than a second composition hierarchy,
# and it is what lets a stream job be composition-declared at all, which is
# what makes its cores reach ``core_names`` (and therefore the staged HDL),
# the resource estimate, and the canonical hash. The order the scan roles
# are listed in is the order their cores enter ``core_names``, which the
# canonical spec hash reads; it is a fact of this module, not of the
# registry's file order.
_SCAN_SHELL_ROLES = (CoreRole.SCAN_READER, CoreRole.SCAN_BROADCAST, CoreRole.SCAN_RECORD_WRITER, CoreRole.SCAN_WRITE_MUX, CoreRole.SHELL_REGISTERS)


def _stream_job_shell(name: str) -> CoreDefinition:
    """The stream-job top ``name`` names, refused unless the registry says
    that core fills that job."""
    options = [candidate.name for candidate in cores_of_role(CoreRole.STREAM_JOB_SHELL)]
    if name not in options:
        raise CompositionError(f"stream_job must name a core with role {CoreRole.STREAM_JOB_SHELL.value!r}, one of {options}, got {name!r}")
    return core(name)


def _stream_job_cores(name: str) -> tuple[str, ...]:
    return (_stream_job_shell(name).name, core_of_role(CoreRole.SHELL_REGISTERS).name)


# the reserved config-binding symbol for the shell's LOAD_PHASE register
# (RegisterOffset.LOAD_PHASE): a core binding ``cfg_load`` to this symbol is
# phase-switched by the host instead of baked, making the composition
# two-phase (LOAD the build image, then PROBE)
LOAD_PHASE_BINDING = "load_phase"

# the handles one sort job names: the table and the two regions the passes
# alternate between
SORT_JOB_HANDLES = 3


class CompositionError(Exception):
    # not a ValueError: pydantic wraps ValueError subclasses raised in
    # model_post_init into ValidationError, and the composition contract is
    # that spec construction raises CompositionError directly
    pass


def _validate_core_params(core_spec: CoreSpec, role: str) -> None:
    """Every module-parameter override on a core must name a parameter the
    core declares as overridable (``CoreDefinition.parameters``) and carry a
    positive integer value (SV sizes are positive; an element type has already
    been resolved to its encoding by then). An unknown name is a typo or a
    param the core does not expose — rejected up front."""
    if not core_spec.params:
        return
    declared = core_spec.definition().parameters
    for name, value in core_spec.params.items():
        if name not in declared:
            known = ", ".join(sorted(declared)) or "none"
            raise CompositionError(f"{role} {core_spec.core!r} has no overridable parameter {name!r} (declared: {known})")
        spec = declared[name]
        if isinstance(value, bool) or not isinstance(value, int):
            raise CompositionError(f"{role} {core_spec.core!r} parameter {name!r} must be a positive int, got {value!r}")
        # the constraint itself lives on ParameterSpec.violation -- one
        # statement of the rule, shared with the spec's own coherence check
        reason = spec.violation(value)
        if reason is not None:
            raise CompositionError(f"{role} {core_spec.core!r} parameter {name!r} {reason}")


def _contract_param(core_spec: CoreSpec, name: str, role: str) -> int:
    """A parameter the composition reads off a core: its override, else the
    default the core declares. A core whose role requires ``name`` but which
    does not declare it raises ``CompositionError``."""
    declared = core_spec.definition().parameters.get(name)
    if declared is None:
        raise CompositionError(f"{role} {core_spec.core!r} declares no {name} parameter")
    return int(core_spec.params.get(name, declared.default))


class CoreSpec(CheckedModel):
    """One registry core plus its config-port bindings (SystemVerilog
    literals or expressions in terms of the top's signals) and any
    module-parameter overrides (``params``: SystemVerilog PARAMETERs, e.g.
    the membership core's ``KEY_SPACE``, that size the built RTL). Config
    ports are runtime bindings; params are elaboration-time sizes.

    A parameter the core declares as an element type may be written as a type
    spelling (``{"FIELD_WIDTH": "int32"}``) and is stored as its encoding, so
    a spec means the same design however it was written and hashes to one
    cache key."""

    core: str
    config: Annotated[Mapping[str, str], *ReadOnly] = Field(default_factory=FrozenMapping)
    # StrictInt: lax coercion (True -> 1, "4" -> 4) would silently satisfy the
    # positive-int parameter contract before _validate_core_params ever ran
    params: Annotated[Mapping[str, StrictInt], *ReadOnly] = Field(default_factory=FrozenMapping)

    @model_validator(mode="before")
    @classmethod
    def _resolve_element_type_params(cls, data):
        """Turn declared type spellings into the encoding the RTL elaborates
        with. Only a parameter the core DECLARES as an element type may be
        spelled this way -- otherwise "int32" on a capacity parameter would
        quietly become 32, which is the class of silent misreading this whole
        mechanism exists to prevent. The registry is consulted only when a
        spelling is actually present, so specs written in integers construct
        exactly as before."""
        if not isinstance(data, Mapping):
            return data
        params = data.get("params")
        if not isinstance(params, Mapping) or not any(isinstance(value, str) for value in params.values()):
            return data
        name = data.get("core")
        if not isinstance(name, str):
            return data
        declared = core(name).parameters
        resolved = {}
        for parameter, value in params.items():
            if isinstance(value, str):
                spec = declared.get(parameter)
                if spec is None or not spec.element_type:
                    raise CompositionError(f"core {name!r} parameter {parameter!r} is not an element type, so it takes an integer, not {value!r}")
                try:
                    value = element_code(value)
                except ElementTypeError as error:
                    raise CompositionError(f"core {name!r} parameter {parameter!r}: {error}") from error
            resolved[parameter] = value
        return {**data, "params": resolved}

    def definition(self) -> CoreDefinition:
        return core(self.core)


class LaneSpec(CheckedModel):
    """One lane of the scan: its cores in stream order. The last core is
    the ``sink``, whose count port backs the lane register block. A first
    core whose registry role is ``lane-partition`` is the lane's row-atomic
    ``partition`` filter. The cores between them are the ``chain`` of
    mid-lane operator stages (filter -> map -> ...), which speak the
    stream+status contract but need no status counter.

    A lane may instead END IN A SPLIT: with ``branches`` its cores are the
    trunk (an optional partition filter, then chain stages, possibly none)
    and every record leaving the trunk reaches every branch, each a lane of
    its own shape -- a sink, or a further split. Each sink keeps its own
    result window (:meth:`ScanCompositionSpec.result_windows`), and a shared
    dispatcher still routes a record to one dispatched lane, so ``count``
    replicas of a branched lane replicate the whole tree. A branch carries
    no partition filter, and a branch that splits again has a trunk of its
    own: a split straight after a split is one split.

    ``branches`` is left out of the canonical form when empty, so a linear
    lane serializes, and hashes, exactly as it did before lanes could
    branch."""

    cores: tuple[CoreSpec, ...]
    branches: tuple[LaneSpec, ...] = Field(default=(), exclude_if=lambda branches: not branches)

    def model_post_init(self, context) -> None:
        super().model_post_init(context)
        if not self.cores and not self.branches:
            raise CompositionError("a lane needs at least one core")
        if len(self.branches) == 1:
            raise CompositionError("a split needs at least two branches; one branch is the rest of the lane's chain")
        for branch in self.branches:
            if branch.partition is not None:
                raise CompositionError(f"branch core {branch.partition.core!r} is a partition filter; only the lane's own trunk takes one")
            if not branch.cores:
                raise CompositionError("a branch that splits again needs a trunk of its own; a split straight after a split is one split")

    @property
    def sink(self) -> CoreSpec:
        if self.branches:
            raise CompositionError("a branched lane has one sink per branch; read sinks")
        return self.cores[-1]

    @property
    def partition(self) -> CoreSpec | None:
        if not self.cores:
            return None
        first = self.cores[0]
        role = first.definition().role is CoreRole.LANE_PARTITION
        return first if role and (len(self.cores) > 1 or self.branches) else None

    @property
    def chain(self) -> tuple[CoreSpec, ...]:
        """The chain stages: the cores between the partition filter and the
        sink, or for a branched lane every trunk core after the partition."""
        stages = self.cores[1:] if self.partition is not None else self.cores
        return stages if self.branches else stages[:-1]

    @property
    def leaves(self) -> tuple[LaneSpec, ...]:
        """The lane's sink segments in depth-first order: the lane itself
        when it does not branch, otherwise each branch's leaves in branch
        order. Each is a linear lane whose cores are the branch's own chain
        and its sink."""
        if not self.branches:
            return (self,)
        return tuple(leaf for branch in self.branches for leaf in branch.leaves)

    @property
    def sinks(self) -> tuple[CoreSpec, ...]:
        """The sink of every leaf, in depth-first order: one result window
        each."""
        return tuple(leaf.cores[-1] for leaf in self.leaves)

    @property
    def heads(self) -> tuple[CoreSpec, ...]:
        """The cores that read the lane's input: its first core, or with no
        trunk the heads of its branches."""
        if self.cores:
            return (self.cores[0],)
        return tuple(head for branch in self.branches for head in branch.heads)

    def tree_cores(self) -> tuple[CoreSpec, ...]:
        """Every core of the lane in depth-first stream order: the trunk,
        then each branch's cores in branch order."""
        return (*self.cores, *(core_spec for branch in self.branches for core_spec in branch.tree_cores()))


@dataclass(frozen=True)
class ResultWindow:
    """One sink's result window as a host sees it. ``index`` is its NoC lane
    register block (``registers.noc_lane_register``) and its place in the
    output addresses a job names; ``lane`` is the dispatched lane it belongs
    to; ``branch`` is the path of branch indices from that lane's root to
    the sink, empty for a lane that does not branch.

    The order is dispatched lane major, then the lane's sinks depth-first,
    so a design whose lanes do not branch has one window per lane at the
    lane's own index. A shared dispatcher partitions records over the
    dispatched lanes, never over windows: every window of one lane sees
    the same records."""

    index: int
    lane: int
    branch: tuple[int, ...]
    sink: CoreSpec


def _segments(lane: LaneSpec) -> tuple[LaneSpec, ...]:
    """The lane and every branch under it, depth-first."""
    return (lane, *(segment for branch in lane.branches for segment in _segments(branch)))


def _lane_windows(lane: LaneSpec, path: tuple[int, ...] = ()) -> tuple[tuple[tuple[int, ...], CoreSpec], ...]:
    if not lane.branches:
        return ((path, lane.cores[-1]),)
    return tuple(window for index, branch in enumerate(lane.branches) for window in _lane_windows(branch, (*path, index)))


class ScanCompositionSpec(CheckedModel):
    """One scan fanned to ``len(lanes)`` lanes with per-lane output
    regions and the NoC lane register block.

    Two fan-out shapes: the default broadcasts the scan to every lane
    (each lane's optional ``partition`` filter selects its rows), or a
    shared ``partitioner`` (e.g. the range partitioner) routes each row
    to exactly one lane — lanes then carry no per-lane partition.

    An optional ``front_unpack`` feed transform (the row-unpack core) sits
    between the burst reader and the fan-out: it widens PACKED rows (half
    the DDR bytes) into the standard 16-byte quad rows, so the fan-out
    still sees the clean 32-bit key it partitions on. It coexists with
    either fan-out shape.

    An optional ``front_gearbox`` sits in the same feed position but
    reframes rather than widens: it turns wide beats into ONE WHOLE
    RECORD per cycle, so the fan-out behind it routes records instead
    of rows. Its bus is therefore a record size, not a row width."""

    name: str
    lanes: tuple[LaneSpec, ...]
    burst_beats: int = 32
    addr_width: int = 32
    # the memory read datapath width (the width-tier catalog knob, the
    # build-level ``width=`` selection): the burst reader's DATA_WIDTH and,
    # in a dispatch-shaped scan, the row framing into the fan-out. 64 keeps
    # the classic single shared M_AXI; wider tiers split a wide read-only
    # master off from the 64-bit record-write master in the walker.
    data_width: int = 64
    partitioner: CoreSpec | None = None
    front_unpack: CoreSpec | None = None
    # THE RECORD GEARBOX: reframes wide beats into whole records so the
    # fan-out behind it consumes one record per cycle instead of one word.
    # It is declared HERE, in the composition, rather than as a build-time
    # flag because it is a core the design INSTANTIATES: it has to reach
    # ``core_names`` (which stages the HDL Vivado compiles) and the
    # canonical spec (which keys the design cache). A geared and an
    # ungeared design are different bitstreams and must not share a hash.
    front_gearbox: CoreSpec | None = None
    # the shell this composition is staged in: None = the DDR scan shell,
    # otherwise the stream-job core that feeds the single lane
    stream_job: str | None = None
    # THE FUSED CHAIN: allow terminal-shaped cores (a join, an aggregator) to
    # sit MID-LANE so their intermediate records never touch DDR — the
    # avoided-materialization shape. The lane still presents exactly one
    # close-out: each fused stage's success status is drained the cycle it
    # appears and only its ERRORS latch into the lane status (the walker emits
    # the protocol; the latch clears per job). Declared, never inferred: a
    # chain that fuses close-outs reads differently at the register level, so
    # the composition says so out loud.
    fused_chain: bool = False
    # THE HANDLE TABLE, opt-in, zero (no table) by default. A positive
    # capacity replaces the job's raw input address with that many
    # generation-checked identities: the host allocator programs the slots
    # over the register aperture (registers.HandleTableRegisterOffset), a job
    # names one, and the shell resolves it or refuses the job
    # (registers.HandleFaultCode). A raw address has no answer for a region
    # that was freed and handed to someone else -- it still reads, it just
    # reads the new tenant's bytes.
    #
    # Declared HERE rather than as a build flag because it is hardware the
    # design carries: a table of flops and a resolve stage in front of the
    # reader. A design with a table is a different bitstream from one without,
    # so the two must not share a cache key.
    #
    # The value is the number of concurrently live allocations the personality
    # must hold, and it is PLANNED: a job naming a slot the table does not
    # have is a fault, never a resize. The ceiling is the emitter's flop
    # budget (dau_build.scan_composition.MAX_HANDLE_TABLE_CAPACITY), enforced
    # where the flops are rather than duplicated here as a second number to
    # keep in step.
    handle_table_capacity: int = 0
    # THE SORT ENGINE: a core that sorts a table held in memory, reading it
    # and writing the sorted rows through the two memory masters itself. A
    # composition naming one is a sort design: it places no lanes, and its
    # top is the register window, the handle table and the engine.
    # ``data_width`` is the engine's beat and ``handle_table_capacity`` holds
    # the three handles a job names.
    sort_engine: CoreSpec | None = None
    # RUNTIME CONFIGURATION: the config ports of every lane core are
    # registers a host writes between jobs (:func:`config_registers`), each
    # reset to the value this spec binds, and one more register enables the
    # lanes a job uses (``registers.LANE_ENABLE_REGISTER``). Left at reset
    # the design is the one the spec names. The front unpack keeps the
    # layouts it is built with: as registers its field offsets and widths
    # turn fixed wiring into shifters on the path from the reader to every
    # lane, which missed 150 MHz on a K325T by 1.7 ns (2026-12-10). A job
    # sets only the ports the front core declares (``job_config``: which of
    # its built-in layouts the job's table is packed in). It is hardware
    # the design carries, so a reconfigurable design and a fixed one are
    # different bitstreams. A fixed design has registers only for the ports
    # a lane core declares a job sets (a key), and no lane enable.
    reconfigurable: bool = False

    def model_post_init(self, context) -> None:
        # composition validation raises CompositionError directly (the public
        # contract consumers catch); model_post_init propagates it unwrapped,
        # unlike a pydantic validator
        super().model_post_init(context)
        if not self.lanes and self.sort_engine is None:
            raise CompositionError("a scan composition needs at least one lane")
        if self.data_width not in (64, 128, 256, 512):
            raise CompositionError(f"data_width must be 64/128/256/512, got {self.data_width}")
        if self.burst_beats < 1:
            raise CompositionError(f"burst_beats must be positive, got {self.burst_beats}")
        # 32 or 64 only. A master of some intermediate width is not a thing
        # anyone builds, and allowing it would mean carrying padding logic
        # through every register slice for a shape with no hardware behind
        # it — the AXI-Lite read path zero-extends cleanly at exactly these
        # two widths and needs an explicit pad at any other.
        if self.addr_width not in (32, 64):
            raise CompositionError(f"addr_width must be 32 or 64, got {self.addr_width}")
        if self.handle_table_capacity < 0:
            raise CompositionError(f"handle_table_capacity must be 0 (no table) or a positive slot count, got {self.handle_table_capacity}")
        if self.reconfigurable:
            self._validate_reconfigurable()
        if self.sort_engine is not None:
            self._validate_sort_engine(self.sort_engine)
            return
        wide_lane = self.is_wide_lane()
        if any(lane.branches for lane in self.lanes):
            self._validate_branched_lanes(wide_lane)
        if wide_lane:
            # THE WIDE LANE: reader beats wire straight into a chain of
            # wide-row-stream stages, SLOTS rows per cycle. One lane takes the
            # stream directly; several take it through the stream broadcast at
            # the beat width, each seeing every row, so no partitioner is
            # involved
            if self.partitioner is not None:
                raise CompositionError("a wide lane consumes the reader stream directly; a shared partitioner cannot feed it")
            for index, lane in enumerate(self.lanes):
                if lane.sink.definition().contract_kind is not ContractKind.WIDE_ROW_STREAM:
                    raise CompositionError(
                        f"lane {index} terminal {lane.sink.core!r} is not a wide-row-stream core; wide lanes share one beat, so every lane must be wide"
                    )
                if lane.partition is not None:
                    raise CompositionError("a wide lane takes no per-lane partition filter (it sees every row by construction)")

            def _slots_of(core_spec: CoreSpec, role: str) -> int:
                if core_spec.definition().contract_kind is not ContractKind.WIDE_ROW_STREAM:
                    raise CompositionError(
                        f"{role} {core_spec.core!r} speaks the 64-bit row-stream contract inside a wide lane; every stage of a "
                        "wide lane must be a wide-row-stream core (mixed framings cannot wire)"
                    )
                return _contract_param(core_spec, "SLOTS", role)

            slots = _slots_of(self.lanes[0].sink, "wide lane terminal")
            for index, lane in enumerate(self.lanes):
                lane_slots = _slots_of(lane.sink, "wide lane terminal")
                if lane_slots != slots:
                    raise CompositionError(f"wide lane SLOTS disagree: lane {index} terminal has {lane_slots}, lane 0 has {slots}")
                for stage in lane.chain:
                    stage_slots = _slots_of(stage, "wide lane chain stage")
                    if stage_slots != slots:
                        raise CompositionError(f"wide lane SLOTS disagree: chain stage {stage.core!r} has {stage_slots}, the terminal has {slots}")
            if self.front_unpack is not None:
                # PACKED wide feed: two different widths, and conflating them
                # is the whole hazard. data_width is the READ width — SLOTS
                # packed 64-bit rows per beat — while the lane downstream of
                # the unpacker sees SLOTS whole 128-bit quad rows, so the
                # front's OUT_WIDTH is what has to match the lane.
                front_width = _contract_param(self.front_unpack, "OUT_WIDTH", "front unpacker")
                if front_width != slots * 128:
                    raise CompositionError(
                        f"the front unpacker emits {front_width}-bit beats but a wide lane at SLOTS={slots} consumes "
                        f"{slots * 128}-bit beats (set the front's OUT_WIDTH = SLOTS x 128)"
                    )
                if self.data_width != slots * 64:
                    raise CompositionError(
                        f"a packed wide feed reads SLOTS packed 64-bit rows per beat; at SLOTS={slots} that is "
                        f"{slots * 64} bits, not data_width={self.data_width} (set data_width = SLOTS x 64)"
                    )
            elif self.data_width != slots * 128:
                raise CompositionError(
                    f"a wide lane at SLOTS={slots} consumes {slots * 128}-bit beats; data_width={self.data_width} does not match "
                    "(set data_width = SLOTS x 128)"
                )
        if self.data_width != 64 and not wide_lane:
            if self.front_unpack is not None:
                raise CompositionError(
                    "a packed front unpacker reads 64-bit packed rows; wide packed reads (data_width > 64) are a follow-up — "
                    "drop the front_unpack to feed quad rows at data_width, or keep data_width=64"
                )
            if self.partitioner is None:
                raise CompositionError(f"a {self.data_width}-bit feed needs a shared partitioner/dispatcher; the stream broadcast is 64-bit only")
        if self.partitioner is not None:
            definition = self.partitioner.definition()
            if definition.kind != CoreKind.OPERATOR:
                raise CompositionError(f"partitioner {self.partitioner.core!r} is not an operator")
            if definition.success_close_out:
                raise CompositionError(
                    f"partitioner {self.partitioner.core!r} emits a success close-out per batch; the lane status mux allows exactly one — "
                    "only the terminal core may close out on success"
                )
            if definition.contract_kind is ContractKind.WIDE_ROW_STREAM:
                raise CompositionError(
                    f"partitioner {self.partitioner.core!r} speaks the wide-row-stream contract; the shared router slot is not a wide chain stage"
                )
            _validate_core_params(self.partitioner, "partitioner")
            # the key-mask dispatcher's mask decode (dest = key & (N-1)) needs
            # a power-of-two partition count; the exact-branch mode does not —
            # the conditional pairing the per-parameter spec cannot express.
            # The effective count is the lane count (the walker derives
            # NUM_PARTITIONS from it) unless a params override names it.
            # the framing widths must AGREE end to end: the feed (data_width,
            # or the unpacker's OUT_WIDTH when packed) frames the rows the
            # partitioner ingests, so a partitioner declaring IN_WIDTH must
            # match it — and one that declares no IN_WIDTH speaks 64-bit
            # two-beat framing only (a wide feed would misframe rows)
            feed_width = self.data_width
            if self.front_unpack is not None:
                feed_width = _contract_param(self.front_unpack, "OUT_WIDTH", "front unpacker")
            # whole-record framing: the partitioner's IN_WIDTH is the RECORD
            # bus, not the feed. A record gearbox in front owns the
            # reconciliation between the reader's beats and that bus (and the
            # RTL elaboration-guards IN_WIDTH == RECORD_WORDS*64), so the
            # feed-framing rule below does not apply.
            record_spec = definition.parameters.get("RECORD_INPUT")
            record_input = record_spec is not None and self.partitioner.params.get("RECORD_INPUT", record_spec.default) == 1
            in_spec = None if record_input else definition.parameters.get("IN_WIDTH")
            if in_spec is None:
                if feed_width != 64 and not record_input:
                    raise CompositionError(
                        f"partitioner {self.partitioner.core!r} declares no IN_WIDTH (64-bit framing only) but the feed frames {feed_width}-bit rows"
                    )
            else:
                in_width = self.partitioner.params.get("IN_WIDTH", in_spec.default)
                if in_width != feed_width:
                    raise CompositionError(
                        f"partitioner {self.partitioner.core!r} IN_WIDTH={in_width} does not match the {feed_width}-bit feed framing "
                        "(data_width, or the front unpacker's OUT_WIDTH)"
                    )
            if definition.role is CoreRole.KEY_DISPATCH:
                # only the exact-branch decode indexes by key directly; MASK
                # bit-selects and HASH shifts, so both need a power of two
                mode = _contract_param(self.partitioner, "MODE", "partitioner")
                if mode != int(DispatchMode.EXACT_BRANCH):
                    partitions = self.partitioner.params.get("NUM_PARTITIONS", len(self.lanes))
                    if partitions & (partitions - 1):
                        raise CompositionError(
                            f"partitioner {self.partitioner.core!r} 'NUM_PARTITIONS' must be a power of two in "
                            f"{DispatchMode(mode).name} mode, got {partitions!r}"
                        )
        if self.stream_job is not None:
            _stream_job_shell(self.stream_job)
            # a stream job stages one core chain: there is no fan-out to
            # partition and no burst feed to re-time
            if len(self.lanes) != 1:
                raise CompositionError(f"a {self.stream_job} composition stages exactly one lane, got {len(self.lanes)}")
            if self.partitioner is not None or self.front_unpack is not None or self.front_gearbox is not None:
                raise CompositionError(f"a {self.stream_job} composition has no fan-out or front stage to configure")
            if self.lanes[0].partition is not None:
                raise CompositionError(f"a {self.stream_job} composition has no fan-out, so its lane takes no partition filter")
            # the stream-job tops wire their core ports at a fixed 64 bits, so
            # a wide terminal or a wide feed describes hardware they cannot
            # lower — the core's rows would simply not fit the job core's port
            if self.data_width != 64:
                raise CompositionError(f"a {self.stream_job} composition feeds 64-bit rows; data_width={self.data_width} has no lowering")
            for stage in (*self.lanes[0].chain, self.lanes[0].sink):
                if stage.definition().contract_kind is ContractKind.WIDE_ROW_STREAM:
                    raise CompositionError(f"{stage.core!r} speaks the wide-row-stream contract; the {self.stream_job} core ports are 64-bit")
            # the handle table is emitted by the SCAN walker, around the burst
            # reader it resolves an address for. A stream-job top is
            # hand-written and has neither the aperture nor a reader to gate,
            # so a capacity declared here would be silently dropped -- which is
            # the raw-address exposure the table exists to close.
            if self.handle_table_capacity:
                raise CompositionError(
                    f"a {self.stream_job} composition has no burst reader to resolve a handle for; its top decodes no handle aperture"
                )
            # the stream-job tops expose no LOAD_PHASE register, so a chain
            # that expects a two-phase load has nothing to drive it
            for stage in (*self.lanes[0].chain, self.lanes[0].sink):
                if LOAD_PHASE_BINDING in stage.config.values():
                    raise CompositionError(f"{stage.core!r} binds {LOAD_PHASE_BINDING}; the {self.stream_job} top has no load-phase register")
        if self.front_gearbox is not None:
            if self.front_gearbox.definition().role is not CoreRole.FRONT_GEARBOX:
                options = [candidate.name for candidate in cores_of_role(CoreRole.FRONT_GEARBOX)]
                raise CompositionError(
                    f"front gearbox {self.front_gearbox.core!r} does not declare role {CoreRole.FRONT_GEARBOX.value!r} ({options})"
                )
            _validate_core_params(self.front_gearbox, "front gearbox")
            if self.data_width <= 64:
                raise CompositionError("front_gearbox requires data_width > 64: a 64-bit feed already delivers one word per cycle")
        if self.front_unpack is not None:
            if self.front_unpack.definition().role is not CoreRole.FRONT_UNPACK:
                raise CompositionError(
                    f"front unpacker {self.front_unpack.core!r} does not declare the {CoreRole.FRONT_UNPACK.value!r} role; the front stage "
                    "widens packed rows after the burst reader and before the fan-out, and only a core declaring that role fills it"
                )
            _validate_core_params(self.front_unpack, "front unpacker")
            # a WIDE lane consumes the unpacker's beats directly — there is no
            # broadcast in that shape, so this width rule does not apply to it
            # (the lane's own SLOTS check above is what constrains the front)
            if self.partitioner is None and not wide_lane:
                unpack_width = _contract_param(self.front_unpack, "OUT_WIDTH", "front unpacker")
                if unpack_width != 64:
                    raise CompositionError(
                        f"front unpacker OUT_WIDTH={unpack_width} feeds the stream broadcast, which is 64-bit only — "
                        "wide unpacked framing needs a shared partitioner/dispatcher (IN_WIDTH to match)"
                    )
        for lane in self.lanes:
            stages = tuple(stage for segment in _segments(lane) for stage in segment.chain)
            if not wide_lane:
                for slot_core, slot_role in (
                    *((sink, "lane sink") for sink in lane.sinks),
                    (lane.partition, "lane partition"),
                    *((stage, "lane chain stage") for stage in stages),
                ):
                    if slot_core is None:
                        continue
                    if slot_core.definition().contract_kind is ContractKind.WIDE_ROW_STREAM:
                        raise CompositionError(
                            f"{slot_role} {slot_core.core!r} speaks the wide-row-stream contract; this lane's fan-out delivers 64-bit "
                            "two-beat rows — a wide core rides only the wide-lane shape (a lane whose TERMINAL is wide)"
                        )
            for sink in lane.sinks:
                definition = sink.definition()
                if definition.kind != CoreKind.OPERATOR:
                    raise CompositionError(f"lane sink {sink.core!r} is {definition.kind.value}, not an operator")
                # the SCAN walker wires this port into the lane's register
                # readback latch, so a scan lane without one cannot be lowered.
                #
                # A stream-job top is hand-written and may or may not consume a
                # counter -- `bram-stream-job` covers both the countless
                # record-batch top and the count-consuming bar top -- so the
                # composition genuinely cannot decide it here. The check that
                # DOES hold is that each top and its declared core agree, and
                # that is pinned where the tops live (dau: the stream-job
                # correspondence tests). Do not read this waiver as "stream
                # jobs need no counter".
                if definition.count_port is None and self.stream_job is None:
                    raise CompositionError(f"lane sink {sink.core!r} does not expose a status counter")
                if not definition.success_close_out:
                    raise CompositionError(
                        f"lane sink {sink.core!r} is silent on success; the record writer's done waits on a consumed close-out, "
                        "so the terminal core must emit one per batch"
                    )
                _validate_core_params(sink, "lane sink")
            if lane.partition is not None and self.partitioner is not None:
                raise CompositionError(f"lane sink {lane.sinks[0].core!r} carries a partition filter but the scan already has a shared partitioner")
            if lane.partition is not None:
                partition = lane.partition.definition()
                if partition.kind != CoreKind.OPERATOR:
                    raise CompositionError(f"lane partition {lane.partition.core!r} is not an operator")
                if partition.success_close_out:
                    raise CompositionError(
                        f"lane partition {lane.partition.core!r} emits a success close-out per batch; the lane status mux allows exactly one — "
                        "only the terminal core may close out on success"
                    )
                _validate_core_params(lane.partition, "lane partition")
            for stage in stages:
                definition = stage.definition()
                if definition.kind != CoreKind.OPERATOR:
                    raise CompositionError(f"lane chain stage {stage.core!r} is {definition.kind.value}, not an operator")
                if definition.success_close_out and not self.fused_chain:
                    raise CompositionError(
                        f"lane chain stage {stage.core!r} emits a success close-out per batch; the lane status mux allows exactly one — "
                        "chain stages must be silent on success, or the composition must declare fused_chain=True (the fused-chain "
                        "protocol: mid-stage close-outs are drained and only their errors reach the lane status)"
                    )
                _validate_core_params(stage, "lane chain stage")
        self._validate_load_phase_shape()

    def _validate_branched_lanes(self, wide_lane: bool) -> None:
        """A branched lane rides the narrow record stream of the scan shell:
        its splits are stream broadcasts the walker places inside the lane."""
        if wide_lane:
            raise CompositionError("a wide lane does not branch: its stages share one beat, and a split inside it is not a shape the shell places")
        if self.stream_job is not None:
            raise CompositionError(f"a {self.stream_job} composition stages one core chain; its lane cannot branch")
        for lane in self.lanes:
            for core_spec in lane.tree_cores() if lane.branches else ():
                if LOAD_PHASE_BINDING in core_spec.config.values():
                    raise CompositionError(f"{core_spec.core!r} binds {LOAD_PHASE_BINDING} in a branched lane; a LOAD image does not split")

    def _validate_reconfigurable(self) -> None:
        for what, placed in (
            ("a sort design", self.sort_engine),
            ("a stream-job shell", self.stream_job),
            ("a shared partitioner", self.partitioner),
        ):
            if placed is not None:
                raise CompositionError(f"a reconfigurable composition cannot place {what}: only lane cores take config registers")
        config_registers(self)

    def _validate_sort_engine(self, engine: CoreSpec) -> None:
        """The sort shape: the engine reads the table and writes the sorted
        rows itself, so no lane, fan-out or front stage sits beside it, and
        every address a job names is a handle."""
        if engine.definition().role is not CoreRole.SORT_ENGINE:
            options = [candidate.name for candidate in cores_of_role(CoreRole.SORT_ENGINE)]
            raise CompositionError(f"sort engine {engine.core!r} does not declare role {CoreRole.SORT_ENGINE.value!r} ({options})")
        _validate_core_params(engine, "sort engine")
        if self.lanes or self.partitioner is not None or self.front_unpack is not None or self.front_gearbox is not None:
            raise CompositionError("a sort composition places the sort engine alone: it takes no lanes, partitioner or front stage")
        if self.stream_job is not None:
            raise CompositionError(f"a sort composition has its own top; stream_job={self.stream_job!r} cannot stage it")
        if self.fused_chain:
            raise CompositionError("a sort composition has no lane chain to fuse")
        beat = _contract_param(engine, "DATA_WIDTH", "sort engine")
        if beat != self.data_width:
            raise CompositionError(
                f"sort engine {engine.core!r} reads and writes {beat}-bit beats; data_width={self.data_width} does not match (set data_width to the engine's DATA_WIDTH)"
            )
        if self.handle_table_capacity < SORT_JOB_HANDLES:
            raise CompositionError(
                f"a sort job names {SORT_JOB_HANDLES} handles (the table and two regions); handle_table_capacity={self.handle_table_capacity} "
                "cannot hold them"
            )

    def _validate_load_phase_shape(self) -> None:
        """The two-phase load shape (v1): a core binding ``cfg_load`` to the
        reserved ``load_phase`` symbol is driven by the shell's LOAD_PHASE
        register, making the composition two-phase (a LOAD job streams the
        core's build image; a PROBE job streams rows). The LOAD image must
        reach every load core unmolested, so the shape is constrained: every
        lane carries one load core in its chain (uniformly — a loadless lane
        would misread the image as rows), no partition filters, no shared
        partitioner (the broadcast delivers the image to every lane), and —
        for a BITMAP_64 load core — ``KEY_SPACE`` a multiple of 128 so the
        ``KEY_SPACE/64``-word image lands on the 16-byte input length grid
        (QUAD_ROWS images are 16-byte rows, always on the grid; a wide load
        core declares the multiple its own beat needs).

        Three of those rules have a way through. A load core behind other
        chain stages takes the image past them: while the phase is set the
        shell holds the stages ahead of it idle and feeds it the lane's input
        directly. A front unpacker would
        re-slice the image words, so it must bind ``cfg_bypass`` to the same
        symbol: the LOAD image then passes it as the quad rows it already
        is. And a reconfigurable composition may hold loadless lanes: every
        lane has an enable, and a LOAD job enables only the lane it loads."""

        def binds_load(core_spec: CoreSpec | None) -> bool:
            return core_spec is not None and core_spec.config.get("cfg_load") == LOAD_PHASE_BINDING

        def stray(core_spec: CoreSpec | None, role: str) -> None:
            if core_spec is None:
                return
            for key, value in core_spec.config.items():
                if value == LOAD_PHASE_BINDING and key != "cfg_load":
                    raise CompositionError(
                        f"{role} {core_spec.core!r} binds {key!r} to the reserved {LOAD_PHASE_BINDING!r} symbol; only cfg_load may"
                    )
            if binds_load(core_spec) and role != "lane chain stage":
                raise CompositionError(
                    f"{role} {core_spec.core!r} binds cfg_load to {LOAD_PHASE_BINDING!r}; a load core must be a chain stage "
                    "(the LOAD image reaches it past the stages ahead of it)"
                )

        def bypasses_load(core_spec: CoreSpec | None) -> bool:
            return core_spec is not None and core_spec.config.get("cfg_bypass") == LOAD_PHASE_BINDING

        stray(self.partitioner, "partitioner")
        if self.front_unpack is not None:
            # the unpacker's bypass select is the one front port the phase drives
            bound = sorted(key for key, value in self.front_unpack.config.items() if value == LOAD_PHASE_BINDING and key != "cfg_bypass")
            if bound:
                raise CompositionError(
                    f"front unpacker {self.front_unpack.core!r} binds {bound[0]!r} to the reserved {LOAD_PHASE_BINDING!r} symbol; only cfg_bypass may"
                )
        stray(self.front_gearbox, "front gearbox")
        # a branched lane binds no load phase at all (_validate_branched_lanes),
        # so it is a loadless lane here
        for lane in self.lanes:
            if lane.branches:
                continue
            stray(lane.sink, "lane sink")
            stray(lane.partition, "lane partition")
            for stage in lane.chain:
                stray(stage, "lane chain stage")
            loads = [stage.core for stage in lane.chain if binds_load(stage)]
            if len(loads) > 1:
                raise CompositionError(f"a lane takes one load core, not {loads}: the LOAD image is bypassed to the first only")

        load_lanes = [lane for lane in self.lanes if not lane.branches and any(binds_load(stage) for stage in lane.chain)]
        if not load_lanes:
            front = self.front_unpack
            if front is not None and bypasses_load(front):
                raise CompositionError(f"front unpacker {front.core!r} binds cfg_bypass to {LOAD_PHASE_BINDING!r}, but no lane loads an image")
            return
        if len(load_lanes) != len(self.lanes) and not self.reconfigurable:
            raise CompositionError(
                "a two-phase composition must carry a load core in the chain of EVERY lane: a loadless lane would misread the "
                f"LOAD image as rows ({len(load_lanes)} of {len(self.lanes)} lanes bind cfg_load to {LOAD_PHASE_BINDING!r})"
            )
        if self.partitioner is not None:
            raise CompositionError("a two-phase composition cannot use a shared partitioner: the LOAD image must broadcast to every lane's load core")
        if self.front_unpack is not None and not bypasses_load(self.front_unpack):
            raise CompositionError(
                f"a two-phase composition's front unpacker must bind cfg_bypass to {LOAD_PHASE_BINDING!r}: unpacking would re-slice the LOAD image words"
            )
        for lane in load_lanes:
            if lane.partition is not None:
                raise CompositionError(
                    f"a two-phase composition cannot use per-lane partition filters: {lane.partition.core!r} would filter the LOAD image"
                )
            load_core = next(stage for stage in lane.chain if binds_load(stage))
            definition = load_core.definition()
            # load capability is registry truth, not config spelling: only a
            # core declaring its LOAD-phase image kind has a cfg_load port
            if definition.load_image is None:
                raise CompositionError(
                    f"chain stage {load_core.core!r} binds cfg_load to {LOAD_PHASE_BINDING!r} but declares no load_image kind; "
                    "only load-capable cores (membership filter, broadcast hash join) can be phase-bound"
                )
            if definition.load_image is LoadImageKind.BITMAP_64:
                # the bitmap image is KEY_SPACE/64 64-bit words = KEY_SPACE/8
                # bytes; it lands on the 16-byte input grid iff KEY_SPACE % 128
                key_space = load_core.params.get("KEY_SPACE", definition.parameters["KEY_SPACE"].default)
                if key_space % 128 != 0:
                    raise CompositionError(
                        f"load core {load_core.core!r} KEY_SPACE={key_space} must be a multiple of 128: the KEY_SPACE/64-word LOAD image "
                        "must land on the 16-byte input length grid"
                    )
            # QUAD_ROWS images are 16-byte build rows — always on the grid

    def is_wide_lane(self) -> bool:
        """Whether this is the wide-lane shape: the lanes' terminals speak the
        wide-row-stream contract, so the reader (or front unpacker) feeds
        them whole beats of quad rows with no partitioner (validated at
        construction). A sort composition has no lanes and is not one."""
        return bool(self.lanes) and self.lanes[0].sinks[0].definition().contract_kind is ContractKind.WIDE_ROW_STREAM

    def wide_fanout_width(self) -> int | None:
        """The beat width the stream broadcast fans out to several wide
        lanes, or None when no wide fan-out is placed (one wide lane takes
        the stream directly; narrow lanes use the 64-bit broadcast)."""
        if not self.is_wide_lane() or len(self.lanes) == 1:
            return None
        slots = int(self.lanes[0].sink.params.get("SLOTS", self.lanes[0].sink.definition().parameters["SLOTS"].default))
        return slots * 128

    def core_names(self) -> tuple[str, ...]:
        """Every registry core the composition instantiates, infrastructure
        included, deduplicated in first-use order. A shared partitioner
        replaces the broadcast.

        This is what stages the HDL a build compiles, so the spec is
        re-validated first: a composition copied past its validators must not
        decide which sources reach the synthesis tool."""
        self.check()
        names: dict[str, None] = {}
        if self.sort_engine is not None:
            # the engine's own cores reach the build through its declared
            # dependencies, like any core's
            return (self.sort_engine.core, core_of_role(CoreRole.SHELL_REGISTERS).name)
        if self.stream_job is not None:
            for name in _stream_job_cores(self.stream_job):
                names.setdefault(name)
        else:
            # a branched lane splits through the stream broadcast whatever
            # fans the scan out to the lanes
            no_broadcast = self.partitioner is not None or (self.is_wide_lane() and self.wide_fanout_width() is None)
            if any(lane.branches for lane in self.lanes):
                no_broadcast = False
            for role in _SCAN_SHELL_ROLES:
                if no_broadcast and role is CoreRole.SCAN_BROADCAST:
                    continue
                names.setdefault(core_of_role(role).name)
        if self.front_gearbox is not None:
            names.setdefault(self.front_gearbox.core)
        if self.front_unpack is not None:
            names.setdefault(self.front_unpack.core)
        if self.partitioner is not None:
            names.setdefault(self.partitioner.core)
        for lane in self.lanes:
            for core_spec in lane.tree_cores():
                names.setdefault(core_spec.core)
        return tuple(names)

    def result_windows(self) -> tuple[ResultWindow, ...]:
        """Every sink's result window, in register-block order: dispatched
        lane major, then the lane's sinks depth-first (see
        :class:`ResultWindow`). A design whose lanes do not branch has one
        window per lane."""
        windows = [(index, path, sink) for index, lane in enumerate(self.lanes) for path, sink in _lane_windows(lane)]
        return tuple(ResultWindow(index=position, lane=lane, branch=path, sink=sink) for position, (lane, path, sink) in enumerate(windows))


def lane_result_bytes(lane: LaneSpec | ResultWindow) -> int | None:
    """The most bytes one job writes as ``lane``'s result: its sink's
    declared bound, or ``None`` when the sink declares none. A host sizes the
    lane's output window by it; a branched lane has a window per sink, so
    pass each of :meth:`ScanCompositionSpec.result_windows`."""
    words = lane.sink.definition().max_result_words(lane.sink.params)
    return None if words is None else words * STREAM_WORD_BYTES


def stream_shape_mismatches(spec: ScanCompositionSpec) -> tuple[str, ...]:
    """Describe every known record-width mismatch without rejecting ``spec``.

    This is detection only: it neither changes composition validity nor inserts
    adapters. Runtime-variable producer widths cannot be compared and are
    intentionally omitted until a concrete output shape exists.
    """
    spec = spec.check()
    mismatches: list[str] = []

    def compare(producer: CoreSpec, consumer: CoreSpec, location: str) -> None:
        emitted = producer.definition().effective_output_record_words(producer.params)
        expected = consumer.definition().effective_record_words(consumer.params)
        if emitted is not None and emitted != expected:
            mismatches.append(
                f"{location}: producer {producer.core!r} emits {emitted}-word records, but consumer {consumer.core!r} expects {expected}-word records"
            )

    # the FEED position holds either front stage: the unpacker widens packed
    # rows, the record gearbox reframes wide beats into whole records. The
    # gearbox was invisible here, so a gearbox at RECORD_WORDS=3 feeding a
    # dispatcher at RECORD_WORDS=4 validated clean and the detector whose
    # whole job is finding record-width mismatches returned ().
    front = spec.front_unpack if spec.front_unpack is not None else spec.front_gearbox
    if front is not None and spec.partitioner is not None:
        compare(front, spec.partitioner, "front feed")

    lane_feed = spec.partitioner if spec.partitioner is not None else front

    def walk(feed: CoreSpec | None, segment: LaneSpec, location: str) -> None:
        # a split hands every branch what left the trunk, so each branch head
        # reads the trunk's last core (or the lane's feed, with no trunk)
        if segment.cores:
            if feed is not None:
                compare(feed, segment.cores[0], f"{location} feed")
            for producer, consumer in pairwise(segment.cores):
                compare(producer, consumer, location)
            feed = segment.cores[-1]
        for branch_index, branch in enumerate(segment.branches):
            walk(feed, branch, f"{location} branch {branch_index}")

    for index, lane in enumerate(spec.lanes):
        walk(lane_feed, lane, f"lane {index}")

    return tuple(mismatches)


def throughput_rows_per_cycle(spec: ScanCompositionSpec, *, stage_pass_fractions: Mapping[int, Sequence[Fraction]] | None = None) -> Fraction:
    """The scheduler's sustained rate in input rows per job-clock cycle.
    Operator rates are declared floors. For per-row results the write
    bandwidth is a simulation estimate, not a guarantee about board DDR.

    The slowest of these factors sets the rate:

    - **front delivery**: the reader hands off ``data_width/128`` quad rows
      per cycle (64-bit staging frames one row per two beats = 1/2). A
      ``front_unpack`` feed re-times packed rows at its ``OUT_WIDTH``:
      64 emits one row per two cycles, 128 one per cycle.
    - **shared fan-out**: a partitioner/dispatcher's own declared ingest.
    - **lane consumption**: with a shared partitioner rows split across
      lanes, so lane rates SUM; a broadcast shows every row to every lane,
      so the SLOWEST lane is the system rate (no summing). A lane's rate
      is the minimum declared ingest over its partition, chain, and
      terminal core.
    - **record output**: a record terminal writes one record per row it
      receives. Each result window has its own writer, but all writers
      share one write port. This estimates saturated bandwidth with even
      routing and no dispatcher stalls. Batch and per-group drains remain
      amortized. For a lane with a partition filter, include that filter
      in the fraction reaching the terminal or the model charges a full copy.

    DISTRIBUTION ASSUMPTION (explicit, not fine print): the partitioned
    sum assumes rows spread across lanes per the partitioner's routing —
    the key-mask dispatcher's declaration already says "mask-distributed
    keys". Adversarial inputs (every key to one lane) degrade to a single
    lane's rate; a scheduler planning for that regime should use
    ``min(lane rates)`` instead. The broadcast path has no such
    assumption (every lane sees every row regardless of keys).

    SELECTIVITY: by default every stage is charged as if EVERY input row
    reached it, which is the worst case and can be badly pessimistic for
    a chain whose slow stage sits behind a filter. q6 is the worked
    example: its map stage sustains one row per seven cycles standalone
    (bench-measured), but two predicates upstream pass ~2% of rows, so
    the map never binds and silicon ran at 0.483 rows/cycle — 3.4x the
    no-selectivity figure. Pass ``stage_pass_fractions`` (lane index ->
    the fraction of INPUT rows reaching each chain stage, in chain order)
    when the caller knows the plan; each stage's rate is then charged
    against the rows it actually sees. Selectivity is data-dependent, so
    the composition never guesses it — that is the planner's to supply.
    """
    return throughput_breakdown(spec, stage_pass_fractions=stage_pass_fractions).rows_per_cycle


_SIZED_LITERAL = re.compile(r"(\d+)'([bdh])([0-9a-fA-F_]+)")
_LITERAL_BASE = {"b": 2, "d": 10, "h": 16}


def sized_literal(text: str) -> tuple[int, int]:
    """The width in bits and the value of a sized, unsigned SystemVerilog
    literal (``32'd8766``, ``4'b0010``, ``8'hFF``), the form a config port
    takes when it is bound to a constant."""
    match = _SIZED_LITERAL.fullmatch(text)
    if match is None:
        raise CompositionError(f"{text!r} is not a sized unsigned literal such as 32'd8766")
    width, value = int(match[1]), int(match[3].replace("_", ""), _LITERAL_BASE[match[2]])
    if width < 1 or value >> width:
        raise CompositionError(f"{text!r} does not fit its own width")
    return width, value


@dataclass(frozen=True)
class ConfigRegister:
    """One config port a job sets as a host sees it: the
    core it belongs to (its lane and its position in the lane's cores, or
    lane None for the front unpack), the window offset of its low word, its
    width and the value it resets to."""

    lane: int | None
    core: int
    port: str
    offset: int
    width: int
    reset: int

    @property
    def words(self) -> int:
        return (self.width + 31) // 32

    def writes(self, value: int) -> tuple[tuple[int, int], ...]:
        """The register writes that set this port to ``value``: (window
        offset, 32-bit word), low word first."""
        if value < 0 or value >> self.width:
            raise ValueError(f"{self.port} is {self.width} bits wide; {value} does not fit")
        return tuple((self.offset + 4 * index, (value >> (32 * index)) & 0xFFFF_FFFF) for index in range(self.words))


def config_registers(spec: ScanCompositionSpec) -> tuple[ConfigRegister, ...]:
    """The config registers of a composition, in window order. On a
    reconfigurable one: the front unpack's job-set ports
    (``CoreDefinition.job_config``), then each lane's cores in stream
    order, a core's ports by name. Port order is by name because the
    canonical spec sorts its keys, so a spec read back from a manifest
    assigns the offsets the build assigned. A composition that is not
    reconfigurable keeps the values it is built with, except the ports a
    lane core declares a job sets: those alone are its registers, and it
    has none when no lane core declares any."""
    if not spec.reconfigurable:
        return _job_config_registers(spec)
    # a register is addressed by its lane and its place in the lane's cores,
    # which a split does not have, and the lane enable is one bit per lane
    if any(lane.branches for lane in spec.lanes):
        raise CompositionError("a reconfigurable composition cannot hold a branched lane: its config registers are addressed by lane and core")
    cores: list[tuple[int | None, int, CoreSpec, Sequence[str]]] = []
    if spec.front_unpack is not None:
        job_config = spec.front_unpack.definition().job_config
        unbound = sorted(set(job_config) - set(spec.front_unpack.config))
        if unbound:
            raise CompositionError(f"front unpacker {spec.front_unpack.core!r} does not bind {unbound}, which a job sets on a reconfigurable design")
        cores.append((None, 0, spec.front_unpack, sorted(job_config)))
    # a port bound to the load phase is driven by the LOAD_PHASE register
    cores.extend(
        (lane_index, position, core_spec, sorted(port for port, value in core_spec.config.items() if value != LOAD_PHASE_BINDING))
        for lane_index, lane in enumerate(spec.lanes)
        for position, core_spec in enumerate(lane.cores)
    )
    return _registers_of(cores)


def _job_config_registers(spec: ScanCompositionSpec) -> tuple[ConfigRegister, ...]:
    """The registers of a composition that is not reconfigurable: the ports
    each lane core declares a job sets (``CoreDefinition.job_config``)."""
    cores: list[tuple[int | None, int, CoreSpec, Sequence[str]]] = []
    for lane_index, lane in enumerate(spec.lanes):
        for position, core_spec in enumerate(lane.tree_cores() if lane.branches else lane.cores):
            job_config = core_spec.definition().job_config
            if not job_config:
                continue
            if lane.branches:
                raise CompositionError(f"{core_spec.core!r} sets ports for a job in a branched lane; a config register is addressed by lane and core")
            unbound = sorted(set(job_config) - set(core_spec.config))
            if unbound:
                raise CompositionError(f"core {core_spec.core!r} does not bind {unbound}, which a job sets")
            cores.append((lane_index, position, core_spec, sorted(job_config)))
    return _registers_of(cores)


def _registers_of(cores: Sequence[tuple[int | None, int, CoreSpec, Sequence[str]]]) -> tuple[ConfigRegister, ...]:
    """A register for each of the ports given for each core, at the window
    offsets they take in that order."""
    registers: list[ConfigRegister] = []
    offset = CONFIG_REGISTER_BASE
    for lane_index, position, core_spec, ports in cores:
        for port in ports:
            try:
                width, reset = sized_literal(core_spec.config[port])
            except CompositionError as error:
                raise CompositionError(f"core {core_spec.core!r} port {port!r} cannot be a config register: {error}") from error
            register = ConfigRegister(lane=lane_index, core=position, port=port, offset=offset, width=width, reset=reset)
            registers.append(register)
            offset += 4 * register.words
    if offset > CONFIG_REGISTER_END:
        raise CompositionError(f"the config registers end at {offset:#x}, past the {CONFIG_REGISTER_END:#x} the register window leaves them")
    return tuple(registers)


@dataclass(frozen=True)
class StageRate:
    """One stage's rate in rows per job-clock cycle. The shared write mux
    accounts for the combined output volume after selectivity."""

    role: str
    core: str
    lane: int | None
    rows_per_cycle: Fraction
    binding: bool = False


@dataclass(frozen=True)
class ThroughputBreakdown:
    """:func:`throughput_rows_per_cycle` with the stages it was computed
    from. Exactly one stage is ``binding``: the one that sets the rate."""

    rows_per_cycle: Fraction
    stages: tuple[StageRate, ...]

    @property
    def binding(self) -> StageRate:
        return next(stage for stage in self.stages if stage.binding)


def throughput_breakdown(spec: ScanCompositionSpec, *, stage_pass_fractions: Mapping[int, Sequence[Fraction]] | None = None) -> ThroughputBreakdown:
    """The rate :func:`throughput_rows_per_cycle` reports, with each stage's
    rate and the stage that binds. Under a shared partitioner the
    lane rates sum, so when the lanes bind the first lane's slowest stage is
    marked."""
    spec = spec.check()
    if spec.sort_engine is not None:
        raise CompositionError(
            "a sort composition has no sustained ingest rate: its job takes passes over the table (see sort_passes), about a cycle per row each"
        )

    def _core_rate(core_spec: CoreSpec, role: str) -> Fraction:
        definition = core_spec.definition()
        ingest = definition.ingest
        if ingest is None:
            raise CompositionError(f"{role} core {core_spec.core!r} declares no ingest rate (required public interface for stream operators)")
        try:
            return ingest.effective(core_spec.params, definition.parameters)
        except ValueError as exc:
            raise CompositionError(f"{role} core {core_spec.core!r}: {exc}") from exc

    front = None
    if spec.front_gearbox is not None:
        # the GEARED feed: a record is `RECORD_WORDS` 64-bit words, so the
        # reader supplies data_width/(64*RECORD_WORDS) whole records per
        # cycle and the gearbox re-times them at its own declared framing
        # rate -- the slower of the two binds, exactly as for the packed feed.
        #
        # The gearbox used to be absent from this function entirely, so a
        # geared composition was priced at the QUAD-ROW delivery of
        # data_width/128 -- 24-byte records read as 16-byte ones, and the
        # gearbox's own one-record-per-cycle ceiling never charged at all.
        # For the 8-lane geared hero at data_width=512 that reads 4 rows/cycle
        # where the front sustains 1, and this number is documented as a
        # GUARANTEED floor.
        record_words = spec.front_gearbox.definition().effective_record_words(spec.front_gearbox.params)
        reader = Fraction(spec.data_width, 64 * record_words)
        front = StageRate("front gearbox", spec.front_gearbox.core, None, _core_rate(spec.front_gearbox, "front gearbox"))
    elif spec.front_unpack is not None:
        # the packed feed: the reader supplies data_width/64 packed rows per
        # beat (a packed row is 8 bytes), and the unpacker re-times them at its
        # own framing rate -- the slower of the two binds.
        #
        # This used to cap at a flat 1 row/cycle, which read the packed path as
        # "one 8-byte row per 64-bit beat" and was true only while data_width
        # was 64. A packed WIDE feed hands over data_width/64 rows per beat, and
        # the flat cap under-reported the silicon-measured eight-slot lane by
        # 8x, pricing it as no faster than the build it replaced.
        reader = Fraction(spec.data_width, 64)
        front = StageRate("front unpacker", spec.front_unpack.core, None, _core_rate(spec.front_unpack, "front unpacker"))
    elif spec.data_width == 64:
        reader = Fraction(1, 2)
    else:
        reader = Fraction(spec.data_width, 128)
    stages = [StageRate("reader", core_of_role(CoreRole.SCAN_READER).name, None, reader)]
    if front is not None:
        stages.append(front)
    # (charged rate, binding stage index) per factor; the first minimum wins
    delivery = (front.rows_per_cycle, 1) if front is not None and front.rows_per_cycle <= reader else (reader, 0)
    partitioner = None
    if spec.partitioner is not None:
        stages.append(StageRate("partitioner", spec.partitioner.core, None, _core_rate(spec.partitioner, "partitioner")))
        partitioner = (stages[-1].rows_per_cycle, len(stages) - 1)

    supplied = stage_pass_fractions or {}
    if supplied and spec.partitioner is not None and len({tuple(v) for v in supplied.values()}) > 1:
        # under a shared partitioner the lane rates are SUMMED, which only
        # holds if routing can shift load toward the faster lanes. Key-based
        # routing cannot: an evenly-fed slow lane binds the whole feed well
        # below the sum. Rather than model routing, refuse the ambiguous case.
        raise CompositionError(
            "stage_pass_fractions must be identical across partitioned lanes: key routing splits rows evenly, so a lane "
            "with worse selectivity binds the feed and the summed-lane model would overpredict"
        )

    lane_rates = []
    lane_binders = []
    for index, lane in enumerate(spec.lanes):
        if lane.branches:
            # every record leaving a split reaches every branch, and the
            # broadcast waits for the slowest, so a branched lane runs at its
            # slowest core anywhere in the tree. Selectivity is not modeled
            # through a split: each branch sees what its trunk passes
            if index in supplied:
                raise CompositionError(f"lane {index} branches; stage_pass_fractions apply to a linear lane")
            limits = []
            if lane.partition is not None:
                stages.append(StageRate("lane partition", lane.partition.core, index, _core_rate(lane.partition, f"lane {index} partition")))
                limits.append((stages[-1].rows_per_cycle, len(stages) - 1))
            for segment in _segments(lane):
                for core_spec in segment.chain:
                    stages.append(StageRate("lane chain stage", core_spec.core, index, _core_rate(core_spec, f"lane {index} chain stage")))
                    limits.append((stages[-1].rows_per_cycle, len(stages) - 1))
                if not segment.branches:
                    stages.append(StageRate("lane terminal", segment.sink.core, index, _core_rate(segment.sink, f"lane {index} terminal")))
                    limits.append((stages[-1].rows_per_cycle, len(stages) - 1))
            lane_rate = min(limits, key=lambda limit: limit[0])
            lane_rates.append(lane_rate[0])
            lane_binders.append(lane_rate[1])
            continue
        # one reach fraction per chain stage PLUS one for the terminal (what
        # LEAVES the final stage), so a chain ending in a filter is not
        # charged the terminal at the wrong point
        passes = [Fraction(f) for f in supplied.get(index, ())]
        if passes and len(passes) != len(lane.chain) + 1:
            raise CompositionError(
                f"lane {index} needs {len(lane.chain) + 1} pass fractions (one per chain stage plus the terminal), got {len(passes)}"
            )
        if any(f < 0 or f > 1 for f in passes):
            raise CompositionError(f"lane {index} pass fractions must lie in [0, 1], got {passes}")
        if not passes:
            passes = [Fraction(1)] * (len(lane.chain) + 1)

        # a stage's rate limits the INPUT stream only in proportion to the
        # rows that reach it: a stage seeing a tenth of the rows can be ten
        # times slower before it binds. A stage nothing reaches cannot bind.
        limits = []
        for position, core_spec in enumerate([*lane.chain, lane.sink]):
            role = "lane terminal" if position == len(lane.chain) else "lane chain stage"
            stages.append(StageRate(role, core_spec.core, index, _core_rate(core_spec, f"lane {index} {role.removeprefix('lane ')}")))
            reaching = passes[position]
            if reaching == 0:
                continue
            limits.append((stages[-1].rows_per_cycle / reaching, len(stages) - 1))
        terminal = len(stages) - 1
        if lane.partition is not None:
            stages.append(StageRate("lane partition", lane.partition.core, index, _core_rate(lane.partition, f"lane {index} partition")))
            limits.append((stages[-1].rows_per_cycle, len(stages) - 1))
        if not limits:
            limits.append((stages[terminal].rows_per_cycle, terminal))
        lane_rate = min(limits, key=lambda limit: limit[0])
        lane_rates.append(lane_rate[0])
        lane_binders.append(lane_rate[1])

    if partitioner is not None:
        # rows split across lanes, so no one stage sets the summed rate: the
        # first lane's slowest stage stands for it, and loses any tie to a
        # stage whose own rate is the result
        factors = [partitioner, delivery, (sum(lane_rates, Fraction(0)), lane_binders[0])]
    else:
        factors = [min(zip(lane_rates, lane_binders, strict=True), key=lambda limit: limit[0]), delivery]
    if spec.stream_job is None:
        # On the reference AXI RAM a saturated write port drains a 32-word
        # burst in 40 clocks: four for grant, address, data setup and response,
        # and four stall clocks. Extrapolate the observed stall cost per
        # word and amortize the fixed cost over the configured burst.
        # A writer also spends one clock per word filling its single buffer.
        drain = Fraction(9, 8) + Fraction(4, spec.burst_beats)
        fanout = len(spec.lanes) if partitioner is not None else 1
        total_words = Fraction(0)
        writer = None
        for window in spec.result_windows():
            sink = window.sink.definition()
            if sink.role is not CoreRole.RECORD_TERMINAL:
                continue
            fractions = supplied.get(window.lane, ())
            share = (Fraction(fractions[-1]) if fractions else Fraction(1)) / fanout
            if not share:
                continue
            words = sink.effective_record_words(window.sink.params)
            total_words += share * words
            if writer is None:
                writer = core_of_role(CoreRole.SCAN_RECORD_WRITER)
            writer_rate = 1 / ((1 + drain) * words)
            stages.append(StageRate("record writer", writer.name, window.lane, writer_rate))
            factors.append((writer_rate / share, len(stages) - 1))
        if total_words:
            mux = core_of_role(CoreRole.SCAN_WRITE_MUX)
            stages.append(StageRate("write mux", mux.name, None, 1 / (drain * total_words)))
            factors.append((stages[-1].rows_per_cycle, len(stages) - 1))
    rate, binding = min(factors, key=lambda factor: factor[0])
    stages[binding] = replace(stages[binding], binding=True)
    return ThroughputBreakdown(rate, tuple(stages))


def sort_passes(spec: ScanCompositionSpec, rows: int) -> int:
    """The passes a sort composition takes over a table of ``rows`` rows:
    one forming sorted runs of the engine's ``CAPACITY`` rows, then one for
    each time ``FAN_IN`` runs merge into one, until one run is left. Each
    pass reads and writes every row once."""
    spec = spec.check()
    if spec.sort_engine is None:
        raise CompositionError(f"composition {spec.name!r} places no sort engine")
    if rows < 1:
        raise ValueError(f"rows must be positive, got {rows}")
    run_rows = _contract_param(spec.sort_engine, "CAPACITY", "sort engine")
    fan_in = _contract_param(spec.sort_engine, "FAN_IN", "sort engine")
    passes = 1
    runs = -(-rows // run_rows)
    while runs > 1:
        runs = -(-runs // fan_in)
        passes += 1
    return passes


def estimated_resources(spec: ScanCompositionSpec, *, part: str, clock_ns: float) -> ResourceEnvelope:
    """Sum the measured resources of every instance the composition places.

    Every core prices from a measurement point keyed by ``part``,
    ``clock_ns`` and module parameters, so both coordinates are required.
    An unmeasured tuple or a timing violation RAISES rather than returning a
    plausible-looking number: a marker could be dropped by a numeric
    consumer, recreating the silent cross-part fallback this API exists to
    prevent. A combinational core's point answers for any clock.
    """
    spec = spec.check()
    lut = ff = dsp = 0
    bram = 0.0

    def add(name: str, params: Mapping[str, int] = {}) -> None:
        nonlocal lut, ff, bram, dsp
        envelope = core(name).resource_measurement(part=part, clock_ns=clock_ns, params=params).usable_envelope()
        lut += envelope.lut
        ff += envelope.ff
        bram += envelope.bram36
        dsp += envelope.dsp

    if spec.sort_engine is not None:
        # the engine's point is the engine whole: its sorter, merge tree,
        # reader and writer are measured inside it
        add(spec.sort_engine.core, spec.sort_engine.params)
        add(core_of_role(CoreRole.SHELL_REGISTERS).name)
        return ResourceEnvelope(lut=lut, ff=ff, bram36=bram, dsp=dsp)
    if spec.stream_job is not None:
        for name in _stream_job_cores(spec.stream_job):
            add(name)
    else:
        for role in (CoreRole.SCAN_READER, CoreRole.SCAN_WRITE_MUX, CoreRole.SHELL_REGISTERS):
            add(core_of_role(role).name)
    if spec.front_gearbox is not None:
        add(spec.front_gearbox.core, spec.front_gearbox.params)
    if spec.front_unpack is not None:
        add(spec.front_unpack.core, spec.front_unpack.params)
    if spec.partitioner is not None:
        add(spec.partitioner.core, spec.partitioner.params)
    elif spec.stream_job is None and not spec.is_wide_lane():
        add(core_of_role(CoreRole.SCAN_BROADCAST).name)
    elif (fanout_width := spec.wide_fanout_width()) is not None:
        # several wide lanes share the beat through the broadcast at its
        # width; a single wide lane takes the stream directly
        add(core_of_role(CoreRole.SCAN_BROADCAST).name, {"DATA_WIDTH": fanout_width})
    for lane in spec.lanes:
        # a stream job's records leave through its job core, so there is no
        # per-lane record writer to price. Pricing one anyway inflated every
        # stream job by a writer plus a broadcast and could fail the fit gate
        # on a design that fits. A branched lane has a writer per sink and a
        # stream broadcast at each split.
        if spec.stream_job is None:
            for _ in lane.sinks:
                add(core_of_role(CoreRole.SCAN_RECORD_WRITER).name)
        for segment in _segments(lane):
            if segment.branches:
                add(core_of_role(CoreRole.SCAN_BROADCAST).name)
        for core_spec in lane.tree_cores():
            add(core_spec.core, core_spec.params)
    return ResourceEnvelope(lut=lut, ff=ff, bram36=bram, dsp=dsp)


# The version of the canonical form, carried as a prefix on every spec hash.
#
# It moves for a change to HOW a spec is canonicalized or to what the hash
# covers -- and the REGISTRY'S
# NAMES ARE PART OF THAT. `canonical_spec_json` serializes a spec against the
# palette that resolves it, so the palette is the text's alphabet, not one of
# its values: drop a name from the registry and every recorded text spelling
# it stops being readable at all, which is a change to the form by the only
# test that matters. A text tagged with a version that cannot read it is the
# defect this prefix exists to prevent, in mirror image -- not two designs
# colliding under one key, but one design losing the key it was filed under.
#
# Bumping invalidates designs containing none of the departed names. That is
# the same trade `HDL_CLOSURE_DIGEST_VERSION` records for the same reason: no
# text written under the old rule means what a reader of the new rule would
# think, and the cheap side of the asymmetry is a cold cache entry.
#
#   13: the hash covers the HDL closure of the design's cores beside the
#       canonical text; a version-12 hash names a design without saying
#       which RTL it was built from (2026-12-13)
#   12: the front unpack holds built-in layouts and binds cfg_layout, which
#       is a register on a reconfigurable design; a version-11 text of a
#       packed design names hardware without either (2026-12-12)
#   11: reconfigurable joined the canonical form (config registers and the
#       lane enable are hardware the design carries, 2026-12-09)
#   10: sort_engine joined the canonical form (a sort design is a spec
#       with an engine and no lanes, 2026-12-04)
#   9: a lane is one ordered list of cores, in place of the sink,
#      partition and chain slots (2026-11-28)
#   7: the core palette dropped its width-named entries, so a version-6 text
#      can name a core this registry cannot resolve (2026-08-24)
#   6: handle_table_capacity joined the canonical form (a table is hardware,
#      so it is design identity, 2026-08-14)
#
# A lane's ``branches`` did NOT move it: the field is written only when a lane
# branches, so every text a version-13 reader wrote still reads the same and
# keeps its hash, and a branched text is refused by a reader that predates it
# (the models forbid unknown fields) rather than misread as a linear lane.
SPEC_CANONICAL_VERSION = "13"


def canonical_spec_json(spec: ScanCompositionSpec) -> str:
    """The canonical serialized form of a composition spec: deterministic
    JSON (sorted keys, compact separators) of the FULL elaborated spec —
    every field, defaults included. The canonical text captures the
    effective design: if a model default ever changes, old and new specs
    produce different text rather than silently sharing a cache key. The
    cost is that growing the spec model changes hashes (a safe cache miss);
    that evolution is the explicit job of SPEC_CANONICAL_VERSION."""
    spec = spec.check()
    payload = spec.model_dump(mode="json")
    return json.dumps(payload, sort_keys=True, separators=(",", ":"))


def design_hdl_closure(spec: ScanCompositionSpec) -> tuple[tuple[str, str], ...]:
    """Every HDL source the design's cores read, with its sha256: the union
    of :meth:`CoreDefinition.hdl_closure` over
    :meth:`ScanCompositionSpec.core_names`, sorted by source."""
    resolve = loaded_cores().get
    entries: dict[str, str] = {}
    for name in spec.core_names():
        entries.update(core(name).hdl_closure(resolve))
    return tuple(sorted(entries.items()))


def spec_hash(spec: ScanCompositionSpec) -> str:
    """The content hash of a composition spec: sha256 over the canonical
    form and the design's HDL closure (:func:`design_hdl_closure`),
    prefixed with the canonical-form version so a deliberate change to the
    canonicalization is distinguishable from a different design. This is
    the design-cache key: a planner-emitted design and a resident built
    design that elaborate to the same spec on the same RTL share one hash.

    The RTL is in it because the spec alone names a design's structure, not
    the hardware built from it. Without it, a core retimed after a build
    left the old bitstream filed under the key the new RTL computes, so the
    cache returned it and a flash was skipped as already done."""
    hdl = "".join(f"{name}\0{digest}\n" for name, digest in design_hdl_closure(spec))
    digest = hashlib.sha256(f"{canonical_spec_json(spec)}\n{hdl}".encode()).hexdigest()
    return f"{SPEC_CANONICAL_VERSION}:{digest}"


def build_id(spec_hash: str, platform: str) -> int:
    """The 64-bit identity a shell advertises: the leading 64 bits of a
    sha256 over the spec's hash and the name of the platform the shell was
    built for.

    A shell's capability words cannot identify a design. Distinct designs
    routinely advertise the same lane count, operator bitmap, host-opcode
    bitmap and sort capacity -- q19-scan and q19-packed-wide are identical
    across all four -- so a host asking "is the device running the design I
    flashed" gets a yes from a board running something else. The spec hash
    distinguishes them by construction, and 64 bits fits the identity
    block's BUILD_ID register pair.

    The platform is in it because one spec builds for several boards and
    the images differ (part, clocking, memory, pins). Built from the spec
    hash alone, two boards' images of one spec advertised the same id,
    and a design cache holding both manifests could not say which one a
    board was running. ``platform`` is the platform's name, as the
    shell-build manifest records it.

    Truncation is safe for this use. BUILD_ID answers "is this the design I
    expect", where the alternative is a handful of shells built by the same
    people, not an adversary searching for a collision; the full hash stays
    in the manifest for anything stronger. Zero is reserved: an unstamped
    shell reads back as zero, so the caller must treat it as "not stamped"
    rather than as a design identity.

    KNOW WHAT THIS DOES NOT IDENTIFY. It names the design's inputs and its
    board, not the image built from them. The spec hash covers the cores'
    RTL, but two bitstreams built from the same spec and RTL for the same
    board at different times — a different shell-top generator, constraints
    or toolchain — carry the SAME id. That is the right
    granularity for "did my flash take" (the alternative resident image is a
    different design) and the wrong one for "is this the exact artifact I
    validated", which only the bitstream digest answers.
    """
    canonical_version(spec_hash)
    if not platform:
        raise ValueError("a build id names the platform the shell was built for; got an empty platform name")
    digest = hashlib.sha256(f"{spec_hash}\n{platform}".encode()).digest()
    return int.from_bytes(digest[:8], "big")


def canonical_version(value: str) -> str:
    """The canonical-form version a recorded spec hash was written under.

    Ask this BEFORE reading the text recorded beside it. The canonical form
    is written against the registry, so a text from an older version can
    name a core this palette no longer carries, and
    :func:`spec_from_canonical` then raises ``UnknownCoreError`` — an error
    that names the registry, which is not the thing at fault. The version is
    the only place a reader can learn that the text predates the palette it
    is being read against, so a version mismatch is a refusal to compare,
    decided without a parse.
    """
    version, separator, _ = value.partition(":")
    if not separator or not version:
        raise ValueError(f"spec hash {value!r} carries no canonical-form version prefix")
    return version


def spec_from_canonical(text: str) -> ScanCompositionSpec:
    """Rebuild a spec from its canonical form. Construction re-validates
    against the registry (kinds, status roles, parameter bounds), so a
    tampered or stale canonical form fails loudly, never builds.

    Reads text canonicalized under the CURRENT ``SPEC_CANONICAL_VERSION``.
    A caller holding a RECORDED text — one out of a build manifest — holds
    the version it was written under too, in the spec hash beside it, and
    must check :func:`canonical_version` first: an older text is refused by
    version, not by whatever the registry happens to say about the first
    departed name it meets.
    """
    return ScanCompositionSpec.model_validate_json(text)
