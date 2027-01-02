# Tile catalog

A tile is a logical operation a query can ask the device for. It states the
polars shapes it answers and the chain of cores that computes them. Tiles
are declared in `dau_core/config/dau-tiles/tiles.yaml`, one
`_target_: dau_core.tiles.TileDefinition` each, and loaded into the ccflow
`ModelRegistry` at `/dau-tiles/<name>`.

Tiles and cores are many to many. `row-predicate-filter` serves the
`compare`, `between`, `in-list` and `in-range` tiles; `compare-columns`
chains `row-map-alu` into `row-predicate-filter`. Two chains that answer the
same shape are two tiles (`in-list`, `in-range` and `in-set` all answer
`is_in`), and a query compiler picks one from how the table is staged.

How lanes are arranged is not a tile. Replication behind the key
dispatcher, the range partitioner ahead of sorter lanes and the front
unpacker are chosen when a design is priced.

## `TileDefinition`

| Field             | Type                         | Description                                                                                                                                                                                                                                     |
| ----------------- | ---------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `name`            | `str`                        | Registry key.                                                                                                                                                                                                                                   |
| `kind`            | `TileKind`                   | `filter`, `map`, `aggregate`, `grouped-aggregate`, `join`, `order` or `window`.                                                                                                                                                                 |
| `description`     | `str`                        | What the tile does and what it needs from the staging.                                                                                                                                                                                          |
| `literals`        | `tuple[str, ...]`            | Placeholder columns that match a literal in the query. Any other placeholder column matches a column, or a sub-expression another tile computes first.                                                                                          |
| `arguments`       | `tuple[str, ...]`            | Bare names a shape reads where polars takes a number (a window size, a row limit).                                                                                                                                                              |
| `expressions`     | `tuple[TileExpression, ...]` | The polars shapes the tile answers. All of them run on the same chain.                                                                                                                                                                          |
| `cores`           | `tuple[TileCore, ...]`       | The chain, in order.                                                                                                                                                                                                                            |
| `result`          | `str \| None`                | What a lane ending in the tile returns to the host, and anything the host finishes. Required for the kinds that end a lane.                                                                                                                     |
| `scale_invariant` | `bool`                       | Whether a row expression computes the same on fixed-point columns: `f(k*x, k*s...) == k*f(x, s...)` for k > 0. True of a clip, false of a product. A compiler lowering a contributed tile needs it before it runs the tile over scaled columns. |

## `TileExpression`

A shape is polars source text, in one of two forms.

| Field         | Type              | Description                                                                                                                                                |
| ------------- | ----------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `expression`  | `str \| None`     | An expression over placeholder columns: `pl.col("value") < pl.col("bound")`.                                                                               |
| `frame`       | `str \| None`     | A query over a placeholder `frame`, for a shape an expression cannot state: a group-by, a join against `other`, a sort or a row limit.                     |
| `config`      | mapping           | The config values this shape selects, usually the operator. Keyed by port, or by `label.port` in a tile with more than one core.                           |
| `null_prefix` | `str \| None`     | How many of a partition's first rows the expression is null on, as an integer expression over the arguments: `window - 1`.                                 |
| `imports`     | `tuple[str, ...]` | Modules the text reads by name besides `pl`, for a package's own expression function: `dau_example.digest(pl.col("value"))` with `imports: [dau_example]`. |

`plan_json` returns the shape as polars serializes it, except that a plugin function call's keyword arguments are their values, where polars writes them pickled. `dau_core.tiles.unpickled_plugins` puts any serialized plan in that form and `pickled_plugins` turns it back into one polars reads.

## `TileCore`

| Field     | Type                 | Description                                                                                                                    |
| --------- | -------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| `core`    | `str`                | The core's registry name.                                                                                                      |
| `wide`    | `str \| None`        | The core doing the same job on the wide row stream, on the same config ports. A tile that needs more than one lane has none.   |
| `as`      | `str \| None`        | A label telling two uses of one core apart. Defaults to the core's name.                                                       |
| `inputs`  | mapping              | Placeholder, or an earlier core's output, to where the core takes it (below).                                                  |
| `output`  | `TileOutput \| None` | The name of what the core produces and where it is written (below). A filter has none.                                         |
| `config`  | mapping              | Config ports held at a fixed value, by the operator's name or as an integer. A list is the values the staging chooses between. |
| `derived` | mapping              | Config ports set from how the table is staged, each with what sets it.                                                         |
| `params`  | mapping              | Module parameters sized from the staged data, each with what sizes it.                                                         |

An input arrives one way:

| Form                                     | Meaning                                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |
| ---------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `cfg_field0`                             | One config port: a field select for a column, a value port for a literal.                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `[cfg_field0, cfg_field1]`               | Several ports, for a column tested more than once or a literal list.                                                                                                                                                                                                                                                                                                                                                                                                                      |
| `{mask: cfg_field_mask}`                 | A config port with one bit per row field.                                                                                                                                                                                                                                                                                                                                                                                                                                                 |
| `{ports: [...], shift: ..., width: ...}` | A column packed into a field with others: the port taking its bit offset and the parameter fixing its width, beside the field select when the core has one.                                                                                                                                                                                                                                                                                                                               |
| `{parameter: WINDOW}`                    | A module parameter the value fixes when the design is built.                                                                                                                                                                                                                                                                                                                                                                                                                              |
| `{ports: [...], function: module:fn}`    | An argument the core cannot take as written, such as a key. The function turns it into one integer per port and a job sets the ports to those. Each port is in the core's `job_config`, so one design serves any value.                                                                                                                                                                                                                                                                   |
| `{source: row-key}`                      | No config port: `row-key`, `row-value`, `row-time`, `load-image` (streamed in the LOAD phase), `row-features` (packed into the row's fields after its own columns, at the offsets the core is built for), `merged` (a second table the host merges into the stream), `joined` (a field the join before it placed in the row), `row-record` (the whole record of the row; the core has no field select for it) or `predicate` (configured by whichever filter tile answers the condition). |

An output is written one way. `{name: difference, ports: [cfg_dst_field]}`
names the config ports selecting the row fields it is written to.
`{name: digest, record: true}` says the core has no such port: its output
record is the result and replaces the row. Giving both, or neither, is
refused.

## Accessors

```python
from dau_core.registry import loaded_tiles, tile

declared = tile("compare-columns")
print([used.core for used in declared.cores])
print(declared.config_for(declared.expressions[2]))
print(declared.placeholders(declared.expressions[2]))
print(len(loaded_tiles()))
```

```
['row-map-alu', 'row-predicate-filter']
{'row-map-alu': {'cfg_op': 'SUB'}, 'row-predicate-filter': {'cfg_constant0': 0, 'cfg_op0': 'LT'}}
('left', 'right')
22
```

`contributed_tiles()` returns the tiles declared outside dau-core's own
catalog. A package contributes a tile the way it contributes a core: a
`TileDefinition` entry in its own composed group. A query compiler lowers
dau-core's tiles with code written for them, and a contributed tile from its
declaration alone.

For an already captured plan, `dau_core.registry.loaded_tile_layouts()`
returns the core chains and config without evaluating Polars expressions
or constructing sample frames. The layout checks core labels, fixed ports
and result declarations. Reading a layout leaves the original definition
in the registry so `tile()` and `loaded_tiles()` still check its expressions.

## What is checked

A `TileDefinition` checks its own wiring where it is declared: every
placeholder reaches a core, every input is a placeholder or an earlier
core's output, and no port is both wired and fixed. The test suite checks
the composed catalog against the registry and the HDL: each named core
exists, each config port and parameter is one its module declares, and each
fixed value is a member of the operator the core says the port takes
(`CoreDefinition.config_operators`).

## See also

- [`CoreDefinition` fields](core-definition.md): what a core declares.
