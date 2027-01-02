"""Read-through access to THIS package's registry of cores.

Composition IS the registry: the definitions live in dau-core's hydra
config tree (``dau-core/cores.yaml``) composed into the ccflow
``ModelRegistry`` at ``/dau-core/<core-name>``, and there is no
Python-literal core list anywhere. These accessors are thin views for
in-process consumers -- tests, shell walking, source staging.

They are deliberately NOT part of the core authoring surface. A third
party declaring a core needs the models in :mod:`dau_core.cores`; it must
never need this module, which knows only about the cores dau-core itself
ships. Keeping the two apart is what lets the surface be reachable by an
author who does not have this repository -- see
``tests/test_public_core_surface.py``, which enforces the direction.
"""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import TYPE_CHECKING, TypeVar

from ccflow import LazyRegistry

from .cores import CoreDefinition, CoreKind, CorePoints, CoreRole, ResourcePoints
from .tiles import TileDefinition, TileLayout

if TYPE_CHECKING:
    from ccflow import ModelRegistry


# the hydra target of a catalog tile, which shares the composed groups with cores
_TILE_TARGET = f"{TileDefinition.__module__}.{TileDefinition.__qualname__}"
# the composed group of ResourcePoints options
_POINTS_GROUP = "points"
# (definition, points) -> the definition with those points, so a core looked
# up twice is the same object twice; the key objects are kept alive here
_WITH_POINTS: dict[tuple[int, tuple[int, ...]], tuple[CoreDefinition, tuple[CorePoints, ...], CoreDefinition]] = {}


class UnknownCoreError(KeyError):
    pass


class UnknownTileError(KeyError):
    pass


class DuplicateTileError(ValueError):
    """Two composed groups declare the same tile name."""


class DuplicateCoreError(ValueError):
    """Two composed groups declare the same core name."""


def _groups() -> tuple[tuple[str, ModelRegistry], ...]:
    """The composed registry groups, dau-core's own first.

    Composing the packaged defaults when ``/dau-core`` is absent is what
    makes every accessor here work from a bare interpreter; a ``/dau-core``
    a consumer already composed (possibly with overrides) is never reloaded.
    """
    from ccflow import ModelRegistry

    root = ModelRegistry.root()
    if root.models.get("dau-core") is None:
        from dau_core.config import load_config

        load_config()
    own = root.models.get("dau-core")
    groups: list[tuple[str, ModelRegistry]] = [("dau-core", own)] if own is not None else []
    groups.extend((name, group) for name, group in root.models.items() if name not in ("dau-core", _POINTS_GROUP) and hasattr(group, "models"))
    return tuple(groups)


def _with_points(definition: CoreDefinition) -> CoreDefinition:
    """``definition`` with the points every selected ``points`` option has for it."""
    from ccflow import ModelRegistry

    group = ModelRegistry.root().models.get(_POINTS_GROUP)
    if group is None or not hasattr(group, "models"):
        return definition
    points = tuple(
        option.cores[definition.name] for option in group.models.values() if isinstance(option, ResourcePoints) and definition.name in option.cores
    )
    if not points:
        return definition
    key = (id(definition), tuple(id(entry) for entry in points))
    if key not in _WITH_POINTS:
        merged = definition
        for entry in points:
            merged = merged.with_points(entry)
        _WITH_POINTS[key] = (definition, points, merged)
    return _WITH_POINTS[key][2]


def _entry(group: ModelRegistry, name: str) -> CoreDefinition | None:
    """``name`` in ``group``, building only that one model.

    A keyed lookup is the whole point: the groups are ccflow
    ``LazyRegistry`` instances, so this materializes one ``CoreDefinition``
    where reading the group's items would materialize all of them.
    """
    if isinstance(group, LazyRegistry):
        pending = group.get_pending_config(name)
        if pending is not None and pending.get("_target_") == _TILE_TARGET:
            return None
    try:
        model = group[name]
    except KeyError:
        return None
    return model if isinstance(model, CoreDefinition) else None


def _declared_names(group: ModelRegistry) -> tuple[str, ...]:
    """Every entry name in ``group``, without building any of its models."""
    return tuple(group.models)


def _declared(name: str) -> tuple[str, CoreDefinition]:
    """The composed core called ``name`` with the group that declares it.

    A keyed lookup per group, so asking for one core builds one model. The
    duplicate check still runs: a name declared by two composed groups is
    refused here exactly as :func:`loaded_cores` refuses it, because a core
    name is how every design, spec hash and cached manifest refers to it.
    """
    found: CoreDefinition | None = None
    found_in = ""
    for group_name, group in _groups():
        model = _entry(group, name)
        if model is None or model is found:
            continue
        if found is not None:
            raise DuplicateCoreError(
                f"core {name!r} is declared by more than one composed group: "
                f"{found.source_package!r} (under {found_in!r}) and {model.source_package!r} "
                f"(under {group_name!r}). Rename one; a core name is how every design, spec hash "
                "and cached manifest refers to it, so resolving this silently would let a design "
                "mean two different things."
            )
        found, found_in = model, group_name
    if found is None:
        known = sorted(loaded_cores())
        raise UnknownCoreError(f"unknown core {name!r}; known: {known}")
    return found_in, _with_points(found)


def core(name: str) -> CoreDefinition:
    """The composed core called ``name``."""
    return _declared(name)[1]


def core_group(name: str) -> str:
    """The config group the core called ``name`` was composed under:
    ``dau-core`` for this package's own, another package's group otherwise.

    A design that places another package's core selects that group in its
    defaults list, and this is how whoever writes the design learns which.
    """
    return _declared(name)[0]


def loaded_cores() -> Mapping[str, CoreDefinition]:
    """Every composed core, name -> definition, dau-core's own first.

    dau-core's cores come from its hydra config tree
    (``dau-core/cores.yaml``) composed into the ccflow ``ModelRegistry`` at
    ``/dau-core/<core-name>``. Composition IS the registry — there is no
    Python-literal core list; these accessors are thin read-through views
    for in-process consumers (tests, dau shell walking). A ``/dau-core``
    subregistry a consumer already composed (possibly with overrides) is the
    source of truth and is never reloaded or overwritten here; the packaged
    defaults load only when it is absent.

    **A CONTRIBUTED core is a core.** A third party composing a
    ``CoreDefinition`` under its own group used to compose successfully,
    register, and then be invisible to every consumer, because this only
    ever read ``/dau-core``: the author did everything right and their core
    silently vanished, with no error to explain it. Any ``CoreDefinition``
    the application composed is returned, whichever group holds it.

    This does not blur the packages. ``source_package`` is the seam that
    tells a foreign core from one of ours, and dau-core's own guards already
    scope themselves by it rather than assuming every registered core is
    theirs. A name collision is raised rather than resolved, because
    silently preferring one definition is the failure this fixes.
    """
    cores: dict[str, CoreDefinition] = {}
    for group_name, group in _groups():
        for name in _declared_names(group):
            model = _entry(group, name)
            if model is None:
                continue
            existing = cores.get(name)
            if existing is not None and existing is not model:
                raise DuplicateCoreError(
                    f"core {name!r} is declared by more than one composed group: "
                    f"{existing.source_package!r} and {model.source_package!r} "
                    f"(the second was found under {group_name!r}). Rename one; a core name is how "
                    "every design, spec hash and cached manifest refers to it, so resolving this "
                    "silently would let a design mean two different things."
                )
            cores[name] = model
    return {name: _with_points(model) for name, model in cores.items()}


def core_for_module(module: str) -> CoreDefinition:
    for definition in loaded_cores().values():
        if definition.module == module:
            return definition
    raise UnknownCoreError(f"no core defines module {module!r}")


def cores_of_kind(kind: CoreKind) -> tuple[CoreDefinition, ...]:
    return tuple(definition for definition in loaded_cores().values() if definition.kind == kind)


def cores_of_role(role: CoreRole) -> tuple[CoreDefinition, ...]:
    """Every composed core declaring ``role``, in registry order."""
    return tuple(definition for definition in loaded_cores().values() if definition.role is role)


def core_of_role(role: CoreRole) -> CoreDefinition:
    """The one composed core declaring ``role``.

    The shell-infrastructure roles are jobs exactly one core fills, and a
    composition selects the core by asking for the job. Zero is a palette
    with a hole in it; two is an ambiguity nothing here can resolve, and
    silently taking the first would make the answer depend on registry
    order, so both refuse.
    """
    found = cores_of_role(role)
    if len(found) != 1:
        names = [definition.name for definition in found]
        raise UnknownCoreError(f"expected exactly one composed core with role {role.value!r}, found {len(found)}: {names}")
    return found[0]


def sources_for(*names: str) -> tuple[Path, ...]:
    """Dependency-closed, deduplicated source paths for a set of cores —
    packages and dependencies first, in registry order."""
    selected: dict[str, CoreDefinition] = {}

    def visit(name: str) -> None:
        definition = core(name)
        for dependency in definition.depends:
            visit(dependency)
        selected.setdefault(definition.name, definition)

    for name in names:
        visit(name)
    ordered = [definition for definition in loaded_cores().values() if definition.name in selected]
    return tuple(definition.source_path() for definition in ordered)


# the group dau-core's own tiles are composed under
_OWN_TILES = "dau-tiles"


_Tile = TypeVar("_Tile", TileLayout, TileDefinition)


def _composed_tiles(model_type: type[_Tile]) -> dict[str, tuple[str, _Tile]]:
    """Every composed tile with the group that declares it, dau-core's own
    first. A name declared twice is refused."""
    tiles: dict[str, tuple[str, _Tile]] = {}
    seen: set[int] = set()
    for group_name, group in _groups():
        if id(group) in seen:
            continue  # Two names for the same registry declare its tiles once.
        seen.add(id(group))
        for name in _declared_names(group):
            pending = group.get_pending_config(name) if isinstance(group, LazyRegistry) else None
            if pending is not None and pending.get("_target_") != _TILE_TARGET:
                continue  # a core; do not build it to find that out
            if pending is not None and model_type is TileLayout:
                # Leave the registry entry pending. A later expression lookup
                # must still validate the original definition against Polars.
                model = TileLayout.model_validate({key: value for key, value in pending.items() if key != "_target_"})
            else:
                model = group[name]
            if not isinstance(model, model_type):
                continue
            if name in tiles and tiles[name][1] is not model:
                raise DuplicateTileError(f"tile {name!r} is declared by more than one composed group (the second under {group_name!r})")
            tiles[name] = (group_name, model)
    return tiles


def loaded_tile_layouts() -> Mapping[str, TileLayout]:
    """Read the core chains and config of an already captured plan without
    evaluating the catalog's Polars source."""
    return {name: layout for name, (_group, layout) in _composed_tiles(TileLayout).items()}


def loaded_tiles() -> Mapping[str, TileDefinition]:
    """Every composed tile of the catalog, name -> definition, dau-core's
    own first.

    dau-core's tiles are composed at ``/dau-tiles/<tile-name>`` from
    ``dau-tiles/tiles.yaml``. A ``TileDefinition`` a contributing package
    composed under its own group is returned too, as a contributed core is;
    a name declared twice is refused.
    """
    return {name: declared for name, (_group, declared) in _composed_tiles(TileDefinition).items()}


def contributed_tiles() -> Mapping[str, TileDefinition]:
    """The composed tiles declared outside dau-core's own catalog, name ->
    definition.

    A query compiler lowers dau-core's tiles with code written for them. A
    contributed tile it has never seen is lowered from its declaration
    alone, so the compiler asks for these separately.
    """
    return {name: declared for name, (group, declared) in _composed_tiles(TileDefinition).items() if group != _OWN_TILES}


def tile(name: str) -> TileDefinition:
    """The composed tile called ``name``.

    A keyed lookup per group, as :func:`core` is, so asking for one tile
    does not read the catalog. A name declared by two composed groups is
    refused here as :func:`loaded_tiles` refuses it.
    """
    found: TileDefinition | None = None
    for group_name, group in _groups():
        try:
            model = group[name]
        except KeyError:
            continue
        if not isinstance(model, TileDefinition) or model is found:
            continue
        if found is not None:
            raise DuplicateTileError(f"tile {name!r} is declared by more than one composed group (the second under {group_name!r})")
        found = model
    if found is None:
        raise UnknownTileError(f"unknown tile {name!r}; known: {sorted(loaded_tiles())}")
    return found
