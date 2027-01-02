"""The tile catalog states which polars expressions the device answers and
which cores compute each one.

The model checks a tile's own wiring where it is declared. These tests check
the composed catalog against the registry and the HDL: a tile names cores
that exist, on config ports and parameters their modules declare.
"""

from __future__ import annotations

import re

import pytest
from ccflow import ModelRegistry
from omegaconf import OmegaConf

from dau_core.composition import LOAD_PHASE_BINDING
from dau_core.cores import ContractKind
from dau_core.registry import DuplicateTileError, UnknownTileError, contributed_tiles, core, loaded_tile_layouts, loaded_tiles, sources_for, tile
from dau_core.tiles import InputSource, TileDefinition, TileInput

_COMPARE = {
    "name": "compare",
    "kind": "filter",
    "description": "keeps rows where a column is under a constant",
    "literals": ["bound"],
    "expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "config": {"cfg_op0": "LT"}}],
    "cores": [{"core": "row-predicate-filter", "inputs": {"value": "cfg_field0", "bound": "cfg_constant0"}}],
}


def _declared(**changes: object) -> dict[str, object]:
    return {**_COMPARE, **changes}


def test_layout_lookup_does_not_evaluate_or_consume_pending_tiles() -> None:
    import subprocess
    import sys

    worker = """
from unittest.mock import patch
from dau_core.config import load_config
from dau_core.registry import loaded_cores, loaded_tile_layouts, loaded_tiles
from dau_core.tiles import TileExpression

root = load_config()
group = root["dau-tiles"]
root.add("also-tiles", group)
assert group.get_pending_config("compare") is not None
with patch.object(TileExpression, "plan_json", side_effect=AssertionError("evaluated a shape")):
    layouts = loaded_tile_layouts()
    assert "row-predicate-filter" in loaded_cores()
assert layouts["compare"].cores[0].core == "row-predicate-filter"
root.remove("also-tiles")
assert group.get_pending_config("compare") is not None
definitions = loaded_tiles()
assert group.get_pending_config("compare") is None
assert definitions.keys() == layouts.keys()
for name, tile in definitions.items():
    assert layouts[name].cores == tile.cores
    assert layouts[name].expressions == tile.expressions
"""
    subprocess.run([sys.executable, "-c", worker], check=True)


def test_layout_lookup_does_not_disable_expression_validation() -> None:
    from ccflow import LazyRegistry
    from hydra.errors import InstantiationException

    group = LazyRegistry()
    invalid = _declared(name="vendor-filter", literals=["missing"])
    group.load_config(OmegaConf.create({"vendor-filter": {"_target_": "dau_core.tiles.TileDefinition", **invalid}}))
    root = ModelRegistry.root()
    root.add("vendor-tiles", group)
    try:
        assert loaded_tile_layouts()["vendor-filter"].literals == ("missing",)
        with pytest.raises(InstantiationException, match="not placeholders"):
            tile("vendor-filter")
    finally:
        root.remove("vendor-tiles")


def test_a_tile_resolves_each_expression_to_per_core_config() -> None:
    declared = TileDefinition.model_validate(_COMPARE)
    (expression,) = declared.expressions
    assert declared.placeholders(expression) == ("value", "bound")
    assert declared.config_for(expression) == {"row-predicate-filter": {"cfg_op0": "LT"}}
    assert declared.cores[0].taken("value").ports == ("cfg_field0",)


def test_a_frame_shape_names_its_columns_and_arguments() -> None:
    declared = TileDefinition.model_validate(
        {
            "name": "top-k",
            "kind": "order",
            "description": "the k rows with the largest key",
            "arguments": ["k"],
            "expressions": [{"frame": 'frame.sort("key", descending=True).head(k)'}],
            "cores": [{"core": "streaming-top-k", "inputs": {"key": {"source": "row-key"}, "k": {"parameter": "K"}}}],
            "result": "k rows",
        }
    )
    assert declared.placeholders(declared.expressions[0]) == ("key", "k")
    assert declared.cores[0].parameters() == ("K",)
    grouped = TileDefinition.model_validate(
        {
            "name": "group-sum",
            "kind": "grouped-aggregate",
            "description": "per-group sums",
            "expressions": [{"frame": 'frame.group_by("group").agg(pl.col("value").sum())'}],
            "cores": [{"core": "wide-group-table-sum", "inputs": {"value": {"mask": "cfg_field_mask"}, "group": {"shift": "cfg_group_shift"}}}],
            "result": "one record per group",
        }
    )
    assert grouped.placeholders(grouped.expressions[0]) == ("group", "value")


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"cores": [{"core": "row-predicate-filter", "inputs": {"value": "cfg_field0"}}]}, "reach no core"),
        (
            {"cores": [{"core": "row-predicate-filter", "inputs": {"value": "cfg_field0", "bound": "cfg_constant0", "other": "cfg_field1"}}]},
            "neither placeholders",
        ),
        ({"literals": ["limit"]}, "not placeholders"),
        ({"expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "config": {"cfg_field0": 1}}]}, "cannot also hold a fixed value"),
        ({"expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "config": {"other-core.cfg_op0": "LT"}}]}, "names no core"),
        ({"expressions": [{"expression": "pl.col("}]}, "not polars source"),
        ({"expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "frame": "frame"}]}, "one of the two"),
        ({"arguments": ["window"]}, "not placeholders"),
        ({"expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "null_prefix": "window - 1"}]}, "not an expression over the arguments"),
        ({"expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "null_prefix": "-1"}]}, "must count rows"),
        ({"expressions": [{"expression": 'pl.col("value") < pl.col("bound")', "null_prefix": "0.5"}]}, "must count rows"),
        ({"expressions": [{"frame": 'frame.filter(pl.col("value") < pl.col("bound"))', "null_prefix": "1"}]}, "a frame query has none"),
        ({"arguments": ["bound"]}, "both a literal and an argument"),
        ({"kind": "map"}, "needs an output"),
        ({"kind": "aggregate"}, "what the lane returns"),
        (
            {
                "cores": [
                    {"core": "row-predicate-filter", "inputs": {"value": {"ports": ["cfg_field0"], "mask": "cfg_mask"}, "bound": "cfg_constant0"}}
                ]
            },
            "one way",
        ),
        (
            {
                "cores": [
                    {
                        "core": "row-predicate-filter",
                        "inputs": {"value": "cfg_field0", "bound": "cfg_constant0"},
                        "output": {"name": "kept", "ports": ["cfg_dst_field"], "record": True},
                    }
                ]
            },
            "written one way",
        ),
        (
            {"cores": [{"core": "row-predicate-filter", "inputs": {"value": "cfg_field0", "bound": "cfg_constant0"}, "output": {"name": "kept"}}]},
            "written one way",
        ),
    ],
)
def test_a_miswired_tile_is_refused(changes: dict[str, object], message: str) -> None:
    with pytest.raises(ValueError, match=message):
        TileDefinition.model_validate(_declared(**changes))


def test_a_shape_counts_the_rows_it_is_null_on() -> None:
    declared = TileDefinition.model_validate(
        {
            "name": "trailing-sum",
            "kind": "map",
            "description": "the sum of a partition's last rows",
            "arguments": ["window"],
            "expressions": [
                {"expression": 'pl.col("value").rolling_sum(window_size=window, min_samples=1).over("partition")'},
                {"expression": 'pl.col("value").rolling_sum(window_size=window).over("partition")', "null_prefix": "window - 1"},
            ],
            "cores": [
                {
                    "core": "row-map-alu",
                    "inputs": {"value": "cfg_src_a", "partition": {"source": "row-key"}, "window": "cfg_shift"},
                    "output": {"name": "sum", "ports": ["cfg_dst"]},
                }
            ],
        }
    )
    total, until_full = declared.expressions
    assert total.null_rows(window=8) == 0
    assert until_full.null_rows(window=8) == 7


def test_a_packed_column_names_its_field_offset_and_width() -> None:
    declared = TileDefinition.model_validate(
        {
            "name": "distinct-count",
            "kind": "grouped-aggregate",
            "description": "distinct values per group",
            "expressions": [{"frame": 'frame.group_by("group").agg(pl.col("value").n_unique())'}],
            "cores": [
                {
                    "core": "vendor-distinct-count",
                    "inputs": {
                        "value": {"ports": ["cfg_value_field"], "shift": "cfg_value_shift", "width": "VALUE_BITS"},
                        "group": {"shift": "cfg_group_shift", "width": "GROUP_BITS"},
                    },
                }
            ],
            "result": "one record per group",
        }
    )
    value = declared.cores[0].taken("value")
    assert value.config_ports() == ("cfg_value_field", "cfg_value_shift")
    assert declared.cores[0].parameters() == ("VALUE_BITS", "GROUP_BITS")
    assert declared.scale_invariant is False


def test_a_core_takes_the_whole_record_and_replaces_it() -> None:
    """A core with no field select and no destination port: the row's whole
    record is the operand and the core's output record is the result."""
    declared = TileDefinition.model_validate(
        {
            "name": "vendor-digest",
            "kind": "map",
            "description": "a digest of the row",
            "expressions": [{"expression": 'pl.col("value").hash()'}],
            "cores": [{"core": "vendor-digest", "inputs": {"value": {"source": "row-record"}}, "output": {"name": "digest", "record": True}}],
        }
    )
    (used,) = declared.cores
    assert used.taken("value").source is InputSource.ROW_RECORD
    assert used.output is not None and used.output.record and used.output.ports == ()
    assert used.wired_ports() == ()


def _halves(key: bytes) -> tuple[int, int]:
    return int.from_bytes(key[:1], "little"), int.from_bytes(key[1:], "little")


def test_a_function_turns_an_argument_into_the_values_a_job_sets_its_ports_to() -> None:
    """An argument a core cannot take as it is: a function of the
    declaring package turns it into one value per port."""
    function = f"{__name__}:_halves"
    declared = TileDefinition.model_validate(
        {
            "name": "vendor-keyed-digest",
            "kind": "map",
            "description": "a keyed digest of the row",
            "arguments": ["key"],
            "expressions": [{"expression": 'pl.col("value").hash(key)'}],
            "cores": [
                {
                    "core": "vendor-keyed-digest",
                    "inputs": {"value": {"source": "row-record"}, "key": {"ports": ["cfg_inner", "cfg_outer"], "function": function}},
                    "output": {"name": "digest", "record": True},
                }
            ],
        }
    )
    key = declared.cores[0].taken("key")
    assert key.config_ports() == ("cfg_inner", "cfg_outer")
    assert key.job_values(b"\x07\x01\x02") == {"cfg_inner": 7, "cfg_outer": 0x0201}
    # the count is the function's to get right, and the refusal says nothing of what it returned
    short = TileInput(ports=("cfg_inner",), function=function)
    with pytest.raises(ValueError, match=r"_halves returned 2 values for the 1 ports \['cfg_inner'\]") as refused:
        short.job_values(b"\x07\x01\x02")
    assert "513" not in str(refused.value) and "x07" not in str(refused.value)
    for wiring in ({"function": function, "parameter": "WINDOW"}, {"function": function, "shift": "cfg_shift"}):
        with pytest.raises(ValueError, match="a function sets ports"):
            TileInput.model_validate(wiring)
    with pytest.raises(ValueError, match="module:callable"):
        TileInput(ports=("cfg_inner",), function="vendor.halves")


def test_a_contributed_tile_is_found_apart_from_the_catalog() -> None:
    """A tile composed under another package's group is a tile, and a
    compiler can ask for the ones dau-core did not declare."""
    entry = {
        **_COMPARE,
        "_target_": "dau_core.tiles.TileDefinition",
        "name": "vendor-clamp",
        "kind": "map",
        "literals": ["lower", "upper"],
        "expressions": [{"expression": 'pl.col("value").clip(pl.col("lower"), pl.col("upper"))'}],
        "cores": [
            {
                "core": "vendor-clamp",
                "inputs": {"value": "cfg_src_field", "lower": "cfg_lower", "upper": "cfg_upper"},
                "output": {"name": "clamped", "ports": ["cfg_dst_field"]},
            }
        ],
        "scale_invariant": True,
    }
    root = ModelRegistry.root()
    assert contributed_tiles() == {}
    root.load_config(OmegaConf.create({"vendor-tiles": {"vendor-clamp": entry}}))
    try:
        assert list(contributed_tiles()) == ["vendor-clamp"]
        assert contributed_tiles()["vendor-clamp"].scale_invariant
        assert "vendor-clamp" in loaded_tiles() and "compare" in loaded_tiles()
    finally:
        root.remove("vendor-tiles")
    root.load_config(OmegaConf.create({"vendor-tiles": {"compare": {**entry, "name": "compare"}}}))
    try:
        with pytest.raises(DuplicateTileError, match="compare"):
            loaded_tile_layouts()
        with pytest.raises(DuplicateTileError, match="compare"):
            loaded_tiles()
        with pytest.raises(DuplicateTileError, match="vendor-tiles"):
            tile("compare")
    finally:
        root.remove("vendor-tiles")


def test_a_shape_reads_the_modules_it_imports() -> None:
    """A package's own expression function is named in a shape the way a
    query names it, through the module the shape imports."""
    from dau_core.tiles import TileExpression

    shape = TileExpression(expression='polars.col("value").abs()', imports=["polars"])
    assert shape.placeholders() == ("value",)
    with pytest.raises(NameError, match="polars"):
        TileExpression(expression='polars.col("value").abs()').evaluate()
    with pytest.raises(ValueError, match="imports a module by its name"):
        TileExpression(expression='pl.col("value")', imports=["polars.plugins"])


def test_a_plugin_call_holds_its_keyword_arguments_as_values(tmp_path) -> None:
    """Polars serializes a plugin call with its keyword arguments pickled. A
    shape's plan holds them as values, so an argument can be read from the
    call, and they pickle again into a plan polars reads back."""
    import io
    import json

    import polars as pl

    from dau_core.tiles import TileExpression, pickled_plugins, unpickled_plugins

    library = tmp_path / "dau_example.abi3.so"
    library.touch()
    shape = TileExpression(
        expression=(
            f'polars.plugins.register_plugin_function(plugin_path={str(library)!r}, function_name="digest", '
            'args=[pl.col("value")], kwargs={"length": length, "key": b"k"}, is_elementwise=True, use_abs_path=True)'
        ),
        imports=["polars"],
    )
    plan = shape.plan_json(("length",))
    (call,) = [node["function"]["FfiPlugin"] for node in _nodes(plan) if "FfiPlugin" in node.get("function", {})]
    assert (call["symbol"], call["kwargs"]) == ("digest", {"length": 2, "key": b"k"})
    assert shape.placeholders(("length",)) == ("value", "length")
    assert unpickled_plugins(plan) == plan
    written = shape.evaluate(length=2).meta.serialize(format="json")
    assert pickled_plugins(plan) == json.loads(written)
    assert pl.Expr.deserialize(io.StringIO(json.dumps(pickled_plugins(plan))), format="json").meta.serialize(format="json") == written
    assert unpickled_plugins({"FfiPlugin": {"symbol": "f", "kwargs": []}}) == {"FfiPlugin": {"symbol": "f", "kwargs": {}}}
    data = list(range(64))
    assert unpickled_plugins({"literal": data})["literal"] is data
    # an argument may be a key: a printed plan never shows one
    assert "b'k'" not in repr(unpickled_plugins(json.loads(written)))


def _nodes(node: object) -> list[dict]:
    if isinstance(node, dict):
        return [node, *(found for value in node.values() for found in _nodes(value))]
    if isinstance(node, list):
        return [found for value in node for found in _nodes(value)]
    return []


def test_a_tile_validates_where_polars_is_not_installed(monkeypatch: pytest.MonkeyPatch) -> None:
    """Reading a shape's placeholders needs polars. Without it the
    declaration still loads, and a compiler, which has polars, checks the
    wiring."""
    from dau_core.tiles import TileExpression

    def unavailable(self: TileExpression, arguments: tuple[str, ...] = ()) -> dict:
        raise ImportError("polars")

    monkeypatch.setattr(TileExpression, "plan_json", unavailable)
    unwired = _declared(cores=[{"core": "row-predicate-filter", "inputs": {"value": "cfg_field0"}}])
    assert TileDefinition.model_validate(unwired).name == "compare"


def test_two_uses_of_one_core_need_labels_and_qualified_config() -> None:
    chain = [
        {
            "core": "row-map-alu",
            "inputs": {"value": "cfg_src_a_field", "bound": "cfg_src_b_field"},
            "output": {"name": "first", "ports": ["cfg_dst_field"]},
        },
        {"core": "row-map-alu", "inputs": {"first": "cfg_src_a_field"}, "output": {"name": "second", "ports": ["cfg_dst_field"]}},
    ]
    with pytest.raises(ValueError, match="distinct labels"):
        TileDefinition.model_validate(_declared(kind="map", cores=chain))
    labelled = [{**chain[0], "as": "one"}, {**chain[1], "as": "two"}]
    with pytest.raises(ValueError, match="must say which core"):
        TileDefinition.model_validate(_declared(kind="map", cores=labelled))
    qualified = [{"expression": 'pl.col("value") < pl.col("bound")', "config": {"two.cfg_op": "SUB"}}]
    declared = TileDefinition.model_validate(_declared(kind="map", cores=labelled, expressions=qualified))
    assert declared.config_for(declared.expressions[0]) == {"one": {}, "two": {"cfg_op": "SUB"}}


def test_the_catalog_composes_and_an_unknown_tile_is_refused() -> None:
    assert tile("compare").name == "compare"
    assert all(name == declared.name for name, declared in loaded_tiles().items())
    with pytest.raises(UnknownTileError, match="known:"):
        tile("no-such-tile")
    # a core's name is not a tile's
    with pytest.raises(UnknownTileError, match="known:"):
        tile("row-predicate-filter")


def _input_ports(name: str) -> set[str]:
    """The input ports the core's module declares."""
    definition = core(name)
    text = "\n".join(path.read_text(encoding="utf-8") for path in sources_for(name) if path.name == definition.source)
    return set(re.findall(r"^\s*input\s+(?:wire\s+)?(?:logic\s+)?(?:signed\s+)?(?:\[[^\]]*\]\s*)*(\w+)\s*,?\s*(?://.*)?$", text, re.MULTILINE))


_USES = [(name, used) for name, declared in loaded_tiles().items() for used in declared.cores]


@pytest.mark.parametrize(("name", "used"), _USES, ids=[f"{name}:{used.label}" for name, used in _USES])
def test_a_tile_names_cores_ports_and_parameters_that_exist(name: str, used) -> None:
    declared = loaded_tiles()[name]
    narrow = core(used.core)
    assert narrow.contract_kind is ContractKind.ROW_STREAM or used.wide is None, f"{used.core} is a wide core; it has no wide sibling"
    names = [used.core]
    if used.wide is not None:
        assert core(used.wide).contract_kind is ContractKind.WIDE_ROW_STREAM
        names.append(used.wide)
    ports = {port for expression in declared.expressions for port in declared.config_for(expression)[used.label]} | set(used.wired_ports())
    parameters = set(used.parameters())
    for core_name in names:
        assert ports <= _input_ports(core_name), f"{core_name} declares no input port {sorted(ports - _input_ports(core_name))}"
        assert parameters <= set(core(core_name).parameters), (
            f"{core_name} declares no parameter {sorted(parameters - set(core(core_name).parameters))}"
        )


@pytest.mark.parametrize(("name", "used"), _USES, ids=[f"{name}:{used.label}" for name, used in _USES])
def test_a_fixed_config_value_is_one_of_the_ports_operators(name: str, used) -> None:
    """A tile fixes a port by the operator's name. The core says which
    operator the port takes, so the name is checked, on the wide sibling
    too."""
    declared = loaded_tiles()[name]
    for expression in declared.expressions:
        for port, value in declared.config_for(expression)[used.label].items():
            for named in value if isinstance(value, tuple) else (value,):
                if isinstance(named, int) or named == LOAD_PHASE_BINDING:
                    continue
                for core_name in filter(None, (used.core, used.wide)):
                    operator = core(core_name).config_operator(port)
                    assert operator is not None, f"{core_name} declares no operator for {port}, which {name} fixes to {named!r}"
                    assert named in operator.__members__, f"{named!r} is not a {operator.__name__}"
