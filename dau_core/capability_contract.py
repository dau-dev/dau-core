"""Composition-derived capability contract: the single source of truth for
what a generated shell can do.

``capability_contract(spec)`` derives the contract from the same
``ScanCompositionSpec`` that generates the shell top, using the registry's
declared HDL facts (opcodes, input types, count ports, contract kinds, row
capacities). Three consumers read it:

- the identity register block (``operator_bitmap`` / ``lane_count`` /
  ``host_opcode_bitmap`` / ``sort_capacity`` words, register map 0.2);
- the shell-build artlink manifest (``to_mapping()``, JSON-able);
- host planners (``to_design()`` for the pushdown scheduler,
  driver capability decode via the manifest mapping).

Hardware truth vs protocol truth is explicit: ``operator_bitmap`` carries
only OperationCodes some core executes in HDL (MIN/MAX/SUM/COUNT);
AVERAGE is never a hardware opcode — when a core provides both SUM and
COUNT it appears in ``host_opcodes`` (the host divides the results at
protocol level), never in ``opcodes``.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from pydantic import Field

from .composition import CoreSpec, LaneSpec, ScanCompositionSpec
from .cores import ContractKind, CoreRole
from .design import DauDesign, OperatorUnit, UnitKind
from .models import CheckedModel
from .registers import CURRENT_REGISTER_MAP_VERSION, RegisterMapVersion
from .registry import core
from .stream import LogicalType, OperationCode

CAPABILITY_CONTRACT_SCHEMA = 4

# the keys ``CapabilityContract.to_mapping`` writes beside the model's own
# fields: the envelope and the derived register words
_CONTRACT_WIRE_KEYS = frozenset({"contract", "schema", "operator_bitmap", "host_opcode_bitmap", "lane_count", "sort_capacity"})


def _exact_keys(mapping: Mapping[str, Any], keys: frozenset[str], what: str) -> Mapping[str, Any]:
    """``mapping`` if it has exactly ``keys``. A missing or misspelled key
    raises instead of reading as an empty default."""
    missing = sorted(keys - mapping.keys())
    unexpected = sorted(mapping.keys() - keys)
    if missing or unexpected:
        raise ValueError(f"{what} mapping: missing keys {missing}, unexpected keys {unexpected}")
    return mapping


def opcode_bitmap(opcodes: tuple[OperationCode, ...]) -> int:
    """The register encoding: bit ``1 << opcode`` per OperationCode."""
    bitmap = 0
    for opcode in opcodes:
        bitmap |= 1 << int(opcode)
    return bitmap


class CoreCapability(CheckedModel):
    """One operator core instance as the contract describes it: registry
    identity, stream contract, HDL opcode truth, instance config, and the
    module parameters it was built with (each declared parameter, at its
    override or its default)."""

    core: str
    module: str
    contract_kind: ContractKind | None
    count_port: str | None
    role: CoreRole | None = None
    opcodes: tuple[OperationCode, ...] = ()
    input_types: tuple[LogicalType, ...] = ()
    unit_kind: UnitKind | None = None
    row_capacity: int | None = None
    config: tuple[tuple[str, str], ...] = ()
    params: tuple[tuple[str, int], ...] = ()

    @property
    def host_opcodes(self) -> tuple[OperationCode, ...]:
        """Protocol-level opcodes the host can compute from this core's
        hardware results: AVERAGE = SUM/COUNT divided host-side. Never
        hardware opcodes and never advertised as such."""
        if OperationCode.SUM in self.opcodes and OperationCode.COUNT in self.opcodes:
            return (OperationCode.AVERAGE,)
        return ()

    def to_mapping(self) -> dict[str, Any]:
        return {
            "core": self.core,
            "module": self.module,
            "contract_kind": self.contract_kind.value if self.contract_kind is not None else None,
            "count_port": self.count_port,
            "role": self.role.value if self.role is not None else None,
            "opcodes": [opcode.name.lower() for opcode in self.opcodes],
            "input_types": [logical_type.name.lower() for logical_type in self.input_types],
            "unit_kind": self.unit_kind.value if self.unit_kind is not None else None,
            "row_capacity": self.row_capacity,
            "config": dict(self.config),
            "params": dict(self.params),
        }

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> CoreCapability:
        mapping = _exact_keys(mapping, frozenset(cls.model_fields), "core capability")
        return cls(
            core=mapping["core"],
            module=mapping["module"],
            contract_kind=ContractKind(mapping["contract_kind"]) if mapping["contract_kind"] is not None else None,
            count_port=mapping["count_port"],
            role=CoreRole(mapping["role"]) if mapping["role"] is not None else None,
            opcodes=tuple(OperationCode[token.upper()] for token in mapping["opcodes"]),
            input_types=tuple(LogicalType[token.upper()] for token in mapping["input_types"]),
            unit_kind=UnitKind(mapping["unit_kind"]) if mapping["unit_kind"] is not None else None,
            row_capacity=mapping["row_capacity"],
            config=tuple(sorted((str(key), str(value)) for key, value in dict(mapping["config"]).items())),
            params=tuple(sorted((str(key), int(value)) for key, value in dict(mapping["params"]).items())),
        )


class LaneCapability(CheckedModel):
    """One scan lane: its cores in stream order. The last is the ``sink``;
    a first core with the ``lane-partition`` role is the lane's
    ``partition`` filter; the cores between them are the ``chain``.

    A lane with ``branches`` splits after its cores (the trunk), each
    branch a lane of its own shape, as ``dau_core.composition.LaneSpec``
    states it. Its sinks are its ``leaves``' sinks, one result window
    each."""

    cores: tuple[CoreCapability, ...] = ()
    branches: tuple[LaneCapability, ...] = ()

    def model_post_init(self, context) -> None:
        super().model_post_init(context)
        if not self.cores and not self.branches:
            raise ValueError("a lane capability needs at least one core")

    @property
    def sink(self) -> CoreCapability:
        if self.branches:
            raise ValueError("a branched lane has one sink per branch; read sinks")
        return self.cores[-1]

    @property
    def partition(self) -> CoreCapability | None:
        if not self.cores:
            return None
        first = self.cores[0]
        return first if first.role is CoreRole.LANE_PARTITION and (len(self.cores) > 1 or self.branches) else None

    @property
    def chain(self) -> tuple[CoreCapability, ...]:
        stages = self.cores[1:] if self.partition is not None else self.cores
        return stages if self.branches else stages[:-1]

    @property
    def leaves(self) -> tuple[LaneCapability, ...]:
        """The sink segments, depth-first: the lane itself when it does not
        branch."""
        if not self.branches:
            return (self,)
        return tuple(leaf for branch in self.branches for leaf in branch.leaves)

    @property
    def sinks(self) -> tuple[CoreCapability, ...]:
        return tuple(leaf.cores[-1] for leaf in self.leaves)

    @property
    def stages(self) -> tuple[CoreCapability, ...]:
        """Every core of the lane but its partition filter: the cores whose
        opcodes the lane executes."""
        trunk = self.cores[1:] if self.partition is not None else self.cores
        return (*trunk, *(stage for branch in self.branches for stage in branch.stages))

    def to_mapping(self) -> dict[str, Any]:
        # written only for a lane that branches, so a linear lane's mapping
        # is the one manifests already on disk carry
        mapping: dict[str, Any] = {"cores": [capability.to_mapping() for capability in self.cores]}
        if self.branches:
            mapping["branches"] = [branch.to_mapping() for branch in self.branches]
        return mapping

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> LaneCapability:
        keys = frozenset({"cores", "branches"} if "branches" in mapping else {"cores"})
        mapping = _exact_keys(mapping, keys, "lane capability")
        return cls(
            cores=tuple(CoreCapability.from_mapping(capability) for capability in mapping["cores"]),
            branches=tuple(cls.from_mapping(branch) for branch in mapping.get("branches", ())),
        )


@dataclass(frozen=True)
class ResultWindowCapability:
    """One result window of a contract, as
    ``dau_core.composition.ResultWindow`` states it: its register block
    ``index``, the dispatched ``lane`` it belongs to, the ``branch`` path to
    its sink (empty for a linear lane) and the sink."""

    index: int
    lane: int
    branch: tuple[int, ...]
    sink: CoreCapability


def _windows(lane: LaneCapability, path: tuple[int, ...] = ()) -> tuple[tuple[tuple[int, ...], CoreCapability], ...]:
    if not lane.branches:
        return ((path, lane.sink),)
    return tuple(window for index, branch in enumerate(lane.branches) for window in _windows(branch, (*path, index)))


class CapabilityContract(CheckedModel):
    """The advertised capability truth of one composed design.

    A config-data model (it is what the shell-build manifest carries and
    what a planner matches against), so a ccflow model like the rest of the
    registry's declarations; ``to_mapping``/``from_mapping`` remain the
    manifest serialization, unchanged, because manifests already on disk
    carry that form."""

    name: str
    lanes: tuple[LaneCapability, ...]
    partitioner: CoreCapability | None = None
    register_map_version: RegisterMapVersion = Field(default_factory=lambda: CURRENT_REGISTER_MAP_VERSION)
    # whether the lanes' chain config ports are runtime registers the host
    # rewrites per job, so a planner matches this design structurally
    # (enough stages of the right kinds) instead of config for config. A
    # fact about the bitstream, carried in its manifest; never a caller's
    # declaration.
    reconfigurable: bool = False
    # the front unpack, when the design reads packed rows: its config is the
    # field layout the staged rows must have and its params the beat it
    # widens to
    front_unpack: CoreCapability | None = None
    # the sort engine of a sort design, which has no lanes: its params say
    # the rows of a run after the first pass (CAPACITY), the runs merged at a
    # time (FAN_IN) and the beat it reads and writes (DATA_WIDTH)
    sort_engine: CoreCapability | None = None

    @property
    def lane_count(self) -> int:
        """The result windows: the NoC lane register blocks the shell
        decodes and advertises in LANE_COUNT, one per sink. Equal to the
        dispatched lanes unless a lane branches."""
        return len(self.result_windows)

    @property
    def dispatched_lane_count(self) -> int:
        """The lanes a shared dispatcher routes records over: each holds
        one or more result windows (:attr:`result_windows`)."""
        return len(self.lanes)

    @property
    def result_windows(self) -> tuple[ResultWindowCapability, ...]:
        """Every result window in register-block order: dispatched lane
        major, then the lane's sinks depth-first."""
        windows = [(index, path, sink) for index, lane in enumerate(self.lanes) for path, sink in _windows(lane)]
        return tuple(ResultWindowCapability(index=position, lane=lane, branch=path, sink=sink) for position, (lane, path, sink) in enumerate(windows))

    @property
    def hardware_opcodes(self) -> tuple[OperationCode, ...]:
        """Union of the lanes' HDL opcodes (terminal cores and chain
        stages), ordered by opcode value."""
        opcodes = {opcode for lane in self.lanes for capability in lane.stages for opcode in capability.opcodes}
        return tuple(sorted(opcodes, key=int))

    @property
    def host_opcodes(self) -> tuple[OperationCode, ...]:
        """Protocol-level opcodes derivable host-side (AVERAGE when a core
        provides both SUM and COUNT); explicitly not hardware opcodes."""
        opcodes = {opcode for lane in self.lanes for capability in lane.stages for opcode in capability.host_opcodes}
        return tuple(sorted(opcodes, key=int))

    @property
    def operator_bitmap(self) -> int:
        return opcode_bitmap(self.hardware_opcodes)

    @property
    def host_opcode_bitmap(self) -> int:
        return opcode_bitmap(self.host_opcodes)

    @property
    def sort_capacity(self) -> int:
        capacities = [sink.row_capacity or 0 for lane in self.lanes for sink in lane.sinks if sink.unit_kind == UnitKind.SORT]
        return max(capacities, default=0)

    def to_design(self) -> DauDesign:
        """The operator inventory this contract advertises: identical lane
        cores that contribute a design unit collapse into one counted unit."""
        counts: dict[CoreCapability, int] = {}
        for sink in (sink for lane in self.lanes for sink in lane.sinks):
            if sink.unit_kind is None:
                continue
            key = CoreCapability(
                core=sink.core,
                module=sink.module,
                contract_kind=sink.contract_kind,
                count_port=sink.count_port,
                role=sink.role,
                opcodes=sink.opcodes,
                input_types=sink.input_types,
                unit_kind=sink.unit_kind,
                row_capacity=sink.row_capacity,
            )
            counts[key] = counts.get(key, 0) + 1
        unit_list: list[OperatorUnit] = []
        for capability, count in counts.items():
            if capability.unit_kind is not None:
                unit_list.append(OperatorUnit(kind=capability.unit_kind, count=count, opcodes=capability.opcodes, input_types=capability.input_types))
        units = tuple(unit_list)
        return DauDesign(name=self.name, units=units)

    def to_mapping(self) -> dict[str, Any]:
        """JSON-able serialization for the shell-build manifest."""
        return {
            "contract": "dau-capability-contract",
            "schema": CAPABILITY_CONTRACT_SCHEMA,
            "name": self.name,
            "register_map_version": f"{self.register_map_version.major}.{self.register_map_version.minor}",
            "operator_bitmap": f"0x{self.operator_bitmap:08x}",
            "host_opcode_bitmap": f"0x{self.host_opcode_bitmap:08x}",
            "lane_count": self.lane_count,
            "sort_capacity": self.sort_capacity,
            "lanes": [lane.to_mapping() for lane in self.lanes],
            "partitioner": self.partitioner.to_mapping() if self.partitioner is not None else None,
            "reconfigurable": self.reconfigurable,
            "front_unpack": self.front_unpack.to_mapping() if self.front_unpack is not None else None,
            "sort_engine": self.sort_engine.to_mapping() if self.sort_engine is not None else None,
        }

    @classmethod
    def from_mapping(cls, mapping: Mapping[str, Any]) -> CapabilityContract:
        if mapping.get("contract") != "dau-capability-contract":
            raise ValueError("not a dau capability contract mapping")
        schema = mapping.get("schema")
        if schema != CAPABILITY_CONTRACT_SCHEMA:
            raise ValueError(f"unsupported capability contract schema {schema!r}")
        mapping = _exact_keys(mapping, frozenset(cls.model_fields) | _CONTRACT_WIRE_KEYS, "capability contract")
        major, _, minor = str(mapping["register_map_version"]).partition(".")
        partitioner = mapping["partitioner"]
        sort_engine = mapping["sort_engine"]
        front_unpack = mapping["front_unpack"]
        return cls(
            name=mapping["name"],
            lanes=tuple(LaneCapability.from_mapping(lane) for lane in mapping["lanes"]),
            partitioner=CoreCapability.from_mapping(partitioner) if partitioner is not None else None,
            register_map_version=RegisterMapVersion(int(major), int(minor)),
            reconfigurable=mapping["reconfigurable"],
            front_unpack=CoreCapability.from_mapping(front_unpack) if front_unpack is not None else None,
            sort_engine=CoreCapability.from_mapping(sort_engine) if sort_engine is not None else None,
        )


def core_capability(core_spec: CoreSpec | str) -> CoreCapability:
    """The registry-declared capability facts of one core instance."""
    spec = CoreSpec(core=core_spec) if isinstance(core_spec, str) else core_spec
    definition = core(spec.core)
    return CoreCapability(
        core=definition.name,
        module=definition.module,
        contract_kind=definition.contract_kind,
        count_port=definition.count_port,
        role=definition.role,
        opcodes=definition.opcodes,
        input_types=definition.opcode_input_types,
        unit_kind=definition.unit_kind,
        row_capacity=definition.row_capacity,
        config=tuple(sorted((str(key), str(value)) for key, value in spec.config.items())),
        params=tuple(sorted((name, spec.params.get(name, parameter.default)) for name, parameter in definition.parameters.items())),
    )


def capability_contract(spec: ScanCompositionSpec) -> CapabilityContract:
    """Derive the capability contract from the composition that generates
    the shell top — same spec, same registry, one source of truth.

    ``reconfigurable`` is the composition's: its config ports are registers
    (:func:`dau_core.composition.config_registers`) and the ``config`` each
    core capability lists is what they reset to."""
    spec = spec.check()

    def lane_capability(lane: LaneSpec) -> LaneCapability:
        return LaneCapability(
            cores=tuple(core_capability(core_spec) for core_spec in lane.cores), branches=tuple(map(lane_capability, lane.branches))
        )

    return CapabilityContract(
        name=spec.name,
        lanes=tuple(map(lane_capability, spec.lanes)),
        partitioner=core_capability(spec.partitioner) if spec.partitioner is not None else None,
        reconfigurable=spec.reconfigurable,
        front_unpack=core_capability(spec.front_unpack) if spec.front_unpack is not None else None,
        sort_engine=core_capability(spec.sort_engine) if spec.sort_engine is not None else None,
    )
