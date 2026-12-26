"""Measurements for a part can come from a config tree outside the package
that declares the core: an option of the ``points`` group on the search path."""

from __future__ import annotations

from pathlib import Path

import pytest
from ccflow import ModelRegistry

from dau_core.config import load_config
from dau_core.cores import UnmeasuredResourceError
from dau_core.registry import core, loaded_cores

PART = "xc7z020clg400-1"
CORE = "int32-map-alu"


def _option(directory: Path, name: str, body: str) -> None:
    group = directory / "points"
    group.mkdir(exist_ok=True)
    (group / f"{name}.yaml").write_text(f"# @package points.{name}\n_target_: dau_core.cores.ResourcePoints\n" + body)


def _points(core_name: str, *, part: str = PART, lut: int = 123, measured_from: str | None = None, params: str | None = None) -> str:
    if params is None:
        params = "{" + ", ".join(f"{name}: {spec.default}" for name, spec in core(core_name).parameters.items()) + "}"
    stamp = f"    measured_from: {measured_from}\n" if measured_from else ""
    return (
        f"cores:\n  {core_name}:\n{stamp}    resources:\n      - part: {part}\n        clock_ns: 8.0\n        params: {params}\n"
        f"        lut: {lut}\n        ff: 45\n        bram36: 0\n        dsp: 0\n        timing: met\n        wns_ns: 1.5\n"
    )


@pytest.fixture
def select(tmp_path: Path):
    """Select points options from a config directory, then drop the group."""

    def compose(*names: str) -> None:
        load_config([f"+points=[{','.join(names)}]"], config_dir=str(tmp_path), overwrite=True)

    yield compose
    root = ModelRegistry.root()
    if "points" in root.models:
        root.remove("points")


def _defaults(core_name: str) -> dict[str, int]:
    return {name: spec.default for name, spec in core(core_name).parameters.items()}


def test_a_selected_option_measures_a_core_on_another_part(tmp_path: Path, select) -> None:
    with pytest.raises(UnmeasuredResourceError, match=PART):
        core(CORE).resource_measurement(part=PART, clock_ns=8.0, params=_defaults(CORE))
    own = len(core(CORE).resources or ())
    _option(tmp_path, "zynq", _points(CORE, measured_from=core(CORE).measured_from))

    select("zynq")

    assert core(CORE).resource_measurement(part=PART, clock_ns=8.0, params=_defaults(CORE)).lut == 123
    assert len(core(CORE).resources or ()) == own + 1
    # every reader of the registry sees the same definition
    assert loaded_cores()[CORE] is core(CORE)


def test_several_options_add_up(tmp_path: Path, select) -> None:
    _option(tmp_path, "zynq", _points(CORE))
    _option(tmp_path, "spartan", _points(CORE, part="xc7s50csga324-1", lut=77))

    select("zynq", "spartan")

    assert core(CORE).resource_measurement(part="xc7s50csga324-1", clock_ns=8.0, params=_defaults(CORE)).lut == 77
    assert core(CORE).resource_measurement(part=PART, clock_ns=8.0, params=_defaults(CORE)).lut == 123


def test_an_unselected_option_adds_nothing(tmp_path: Path) -> None:
    _option(tmp_path, "zynq", _points(CORE))
    load_config(config_dir=str(tmp_path), overwrite=True)
    with pytest.raises(UnmeasuredResourceError, match=PART):
        core(CORE).resource_measurement(part=PART, clock_ns=8.0, params=_defaults(CORE))


def test_points_measured_from_other_hdl_are_refused(tmp_path: Path, select) -> None:
    assert core(CORE).measured_from is not None
    _option(tmp_path, "stale", _points(CORE, measured_from="1:" + "0" * 64))
    select("stale")
    with pytest.raises(ValueError, match="measure the core again"):
        core(CORE)


def test_a_point_repeating_the_package_coordinate_is_refused(tmp_path: Path, select) -> None:
    resources = core(CORE).resources
    assert resources
    own = resources[0]
    params = "{" + ", ".join(f"{name}: {value}" for name, value in own.params.items()) + "}"
    body = _points(CORE, part=own.part, params=params).replace("clock_ns: 8.0", f"clock_ns: {own.clock_ns}")
    _option(tmp_path, "repeat", body)
    select("repeat")
    with pytest.raises(ValueError, match="duplicate resource measurement coordinate"):
        core(CORE)


def test_a_point_with_other_parameters_is_refused(tmp_path: Path, select) -> None:
    _option(tmp_path, "wrong", _points(CORE, params="{NO_SUCH_PARAMETER: 1}"))
    select("wrong")
    with pytest.raises(ValueError, match="do not match declared parameters"):
        core(CORE)
