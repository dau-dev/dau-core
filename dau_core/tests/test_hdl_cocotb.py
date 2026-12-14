from __future__ import annotations

from pathlib import Path
from shutil import which

import pytest

from dau_core.element_types import element_code
from dau_core.hdl import (
    DAU_AXI_RAM_SIM_SV,
    DAU_HDL_INCLUDE_DIR,
)

_COCOTB_BENCH_PREFIX = "dau_core.tests.cocotb_benches"
_SV_TB_DIR = Path(__file__).parent / "sv"


def _bar_noc_sim_sv(tmp_path: Path) -> Path:
    """Generate the broadcast-NoC sim harness (four key-filtered bar lanes)
    from the same composition data the shell top is walked from."""
    scan_composition = pytest.importorskip("dau_build.scan_composition", reason="dau-build not installed")
    composition = scan_composition.ScanComposition(
        name="bar-noc-4",
        module_name="dau_axi_bar_noc",
        burst_beats=16,
        lanes=tuple(
            scan_composition.Lane(
                cores=(
                    scan_composition.CoreInstance(
                        module="dau_pair_key_filter",
                        config={"cfg_key_mask": "32'd3", "cfg_key_match": f"32'd{lane}"},
                        lane_partition=True,
                    ),
                    scan_composition.CoreInstance(module="dau_bar_aggregation", config={"cfg_mode": "2'd0", "cfg_row_count": "64'd0"}),
                ),
                count_port="bar_count",
            )
            for lane in range(4)
        ),
    )
    path = tmp_path / "dau_axi_bar_noc_sim.v"
    path.write_text(scan_composition.generate_scan_composition_sim_sv(composition, module_name="dau_axi_bar_noc_sim"))
    return path


def _sort_noc_sim_sv(tmp_path: Path) -> Path:
    """Generate the sorted-scan sim harness (shared range partitioner into
    four sorter lanes) with the splitters surfaced as a testbench-driven
    config input."""
    scan_composition = pytest.importorskip("dau_build.scan_composition", reason="dau-build not installed")
    composition = scan_composition.ScanComposition(
        name="sorted-scan",
        module_name="dau_axi_sort_noc",
        burst_beats=16,
        lanes=tuple(
            scan_composition.Lane(cores=(scan_composition.CoreInstance(module="dau_bitonic_sorter"),), count_port="sorted_count") for _ in range(4)
        ),
        partitioner=scan_composition.CoreInstance(
            module="dau_range_partitioner",
            config={"cfg_splitters": "cfg_splitters"},
        ),
    )
    path = tmp_path / "dau_axi_sort_noc_sim.v"
    path.write_text(
        scan_composition.generate_scan_composition_sim_sv(
            composition,
            module_name="dau_axi_sort_noc_sim",
            config_inputs={"cfg_splitters": 96},
        )
    )
    return path


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_int32_stream_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_aggregation_pkg.sv",
            DAU_HDL_INCLUDE_DIR / "dau_stream_aggregation.sv",
        ),
        hdl_toplevel="dau_stream_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_stream_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("in_width", "record_words"), [(128, 3), (256, 3), (512, 3), (512, 2)])
def test_record_gearbox_runs_real_cocotb_against_systemverilog(tmp_path: Path, in_width: int, record_words: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_record_gearbox.sv",),
        hdl_toplevel="dau_record_gearbox",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_record_gearbox_tb",
        tmp_path=tmp_path,
        parameters={"IN_WIDTH": in_width, "RECORD_WORDS": record_words},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_wide_ingest_chain_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_record_gearbox.sv",
            DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",
            _SV_TB_DIR / "dau_wide_ingest_chain.sv",
        ),
        hdl_toplevel="dau_wide_ingest_chain",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_ingest_chain_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_arrow_lite_stream_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_aggregation_pkg.sv",
            DAU_HDL_INCLUDE_DIR / "dau_arrow_lite_stream_aggregation.sv",
        ),
        hdl_toplevel="dau_arrow_lite_stream_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_arrow_lite_stream_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_bar_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_bar_aggregation.sv",),
        hdl_toplevel="dau_bar_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_bar_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_asof_backward_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_asof_backward.sv",),
        hdl_toplevel="dau_asof_backward",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_asof_backward_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.parametrize("payload_words", [0, 2])
@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_time_bucket_key_runs_real_cocotb_against_systemverilog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, payload_words: int) -> None:
    monkeypatch.setenv("DAU_PAYLOAD_WORDS", str(payload_words))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_time_bucket_key.sv",),
        hdl_toplevel="dau_time_bucket_key",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_time_bucket_key_tb",
        tmp_path=tmp_path,
        parameters={"PAYLOAD_WORDS": payload_words},
    )


@pytest.mark.parametrize(("in_words", "out_words"), [(7, 3), (11, 1), (1, 1)])
@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_record_gather_runs_real_cocotb_against_systemverilog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, in_words: int, out_words: int) -> None:
    monkeypatch.setenv("DAU_GATHER_IN_WORDS", str(in_words))
    monkeypatch.setenv("DAU_GATHER_OUT_WORDS", str(out_words))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_int32_record_gather.sv",),
        hdl_toplevel="dau_int32_record_gather",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_int32_record_gather_tb",
        tmp_path=tmp_path,
        parameters={"IN_WORDS": in_words, "OUT_WORDS": out_words},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_hero_datapath_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    # the full fused temporal datapath: as-of -> feature -> bucket -> generic
    # aggregator -> rolling-moments, golden-equal end to end
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_asof_backward.sv",
            DAU_HDL_INCLUDE_DIR / "dau_market_feature.sv",
            DAU_HDL_INCLUDE_DIR / "dau_time_bucket_key.sv",
            DAU_HDL_INCLUDE_DIR / "dau_grouped_field_aggregation.sv",
            DAU_HDL_INCLUDE_DIR / "dau_rolling_moments.sv",
            _SV_TB_DIR / "dau_hero_datapath.sv",
        ),
        hdl_toplevel="dau_hero_datapath",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_hero_datapath_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_bucket_agg_chain_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    # the fused, fully-generic bar stage: time-bucket key -> generic aggregator,
    # selected into OHLCV bars downstream (no finance-specific bar core)
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_time_bucket_key.sv",
            DAU_HDL_INCLUDE_DIR / "dau_grouped_field_aggregation.sv",
            _SV_TB_DIR / "dau_bucket_agg_chain.sv",
        ),
        hdl_toplevel="dau_bucket_agg_chain",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_bucket_agg_chain_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_market_feature_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_market_feature.sv",),
        hdl_toplevel="dau_market_feature",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_market_feature_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("sign_rule", "output_words"), [(1, 9), (1, 7), (0, 9)])
def test_market_feature_parameters_match_golden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sign_rule: int, output_words: int) -> None:
    # the Lee-Ready sign and the appended spread products, alone and together;
    # the default build is the test above
    monkeypatch.setenv("DAU_MARKET_FEATURE_SIGN_RULE", str(sign_rule))
    monkeypatch.setenv("DAU_MARKET_FEATURE_OUTPUT_WORDS", str(output_words))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_market_feature.sv",),
        hdl_toplevel="dau_market_feature",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_market_feature_tb",
        tmp_path=tmp_path,
        parameters={"SIGN_RULE": sign_rule, "OUTPUT_WORDS": output_words},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_asof_feature_chain_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    # the fused align -> derive datapath: the as-of core streams market rows
    # straight into the feature core (same 4-word record, no reformatting)
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_asof_backward.sv",
            DAU_HDL_INCLUDE_DIR / "dau_market_feature.sv",
            _SV_TB_DIR / "dau_asof_feature_chain.sv",
        ),
        hdl_toplevel="dau_asof_feature_chain",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_asof_feature_chain_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_rolling_moments_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_rolling_moments.sv",),
        hdl_toplevel="dau_rolling_moments",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_rolling_moments_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_grid_sampled_variance_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_grid_sampled_variance.sv",),
        hdl_toplevel="dau_grid_sampled_variance",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_grid_sampled_variance_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("value_width", [32, 64])
@pytest.mark.parametrize("find_max", [1, 0])
def test_rolling_extremum_matches_golden(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value_width: int, find_max: int) -> None:
    """Every build of the core against the same golden.

    The point of the parameter sweep is the core's claim: extremum does not
    depend on the width it is computed in, so ONE implementation serves every
    signed integer type. If that were wrong, a width would disagree with the
    golden here rather than on silicon.
    """
    monkeypatch.setenv("DAU_EXTREMUM_VALUE_WIDTH", str(value_width))
    monkeypatch.setenv("DAU_EXTREMUM_FIND_MAX", str(find_max))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_rolling_extremum.sv",),
        hdl_toplevel="dau_rolling_extremum",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_rolling_extremum_tb",
        tmp_path=tmp_path,
        parameters={"WINDOW": 4, "VALUE_WIDTH": value_width, "FIND_MAX": find_max},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_rolling_extremum_window_eight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A second window depth: the Hillis-Steele network gains a stage, and the
    per-symbol reset has to keep working across it."""
    monkeypatch.setenv("DAU_EXTREMUM_WINDOW", "8")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_rolling_extremum.sv",),
        hdl_toplevel="dau_rolling_extremum",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_rolling_extremum_tb",
        tmp_path=tmp_path,
        parameters={"WINDOW": 8},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_rolling_moments_window_two(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # WINDOW=2 is the minimum legal window (a size-1 sample variance is
    # undefined); the WINDOW-agnostic bench reads the env var to size its
    # expectations to the DUT.
    monkeypatch.setenv("DAU_ROLLING_WINDOW", "2")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_rolling_moments.sv",),
        hdl_toplevel="dau_rolling_moments",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_rolling_moments_tb",
        tmp_path=tmp_path,
        parameters={"WINDOW": 2},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_streaming_dedup_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_streaming_dedup.sv",),
        hdl_toplevel="dau_streaming_dedup",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_streaming_dedup_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_streaming_top_k_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_streaming_top_k.sv",),
        hdl_toplevel="dau_streaming_top_k",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_streaming_top_k_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_streaming_top_k_k_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # K=1 is the degenerate single-max case; the K-agnostic bench reads the env
    # var to size its expectations to the DUT.
    monkeypatch.setenv("DAU_TOP_K", "1")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_streaming_top_k.sv",),
        hdl_toplevel="dau_streaming_top_k",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_streaming_top_k_tb",
        tmp_path=tmp_path,
        parameters={"K": 1},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_axi_bar_job_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_axi_stream_job.sv",
            DAU_HDL_INCLUDE_DIR / "dau_bar_aggregation.sv",
            Path(str(DAU_AXI_RAM_SIM_SV)),
            _SV_TB_DIR / "dau_axi_bar_job_sim.sv",
        ),
        hdl_toplevel="dau_axi_bar_job_sim",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_axi_bar_job_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_pair_key_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_pair_key_filter.sv",),
        hdl_toplevel="dau_pair_key_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_pair_key_filter_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_range_partitioner_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_range_partitioner.sv",),
        hdl_toplevel="dau_range_partitioner",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_range_partitioner_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("data_width", [64, 128, 256, 512])
def test_burst_reader_streams_exactly_at_every_width_tier(tmp_path: Path, data_width: int) -> None:
    """The width-tier contract: the reader reproduces the memory window
    bit-exactly at every catalog DATA_WIDTH (64/128/256/512)."""
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_axi_burst_reader.sv",),
        hdl_toplevel="dau_axi_burst_reader",
        test_module="dau_core.tests.cocotb_benches.dau_axi_burst_reader_tb",
        tmp_path=tmp_path,
        parameters={"DATA_WIDTH": data_width},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_bitonic_sorter_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_bitonic_sorter.sv",),
        hdl_toplevel="dau_bitonic_sorter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_bitonic_sorter_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("capacity", [2, 4])
def test_bitonic_sorter_small_capacity(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: int) -> None:
    # CAPACITY=2 is the minimum legal network (a single compare-exchange);
    # CAPACITY=4 is the smallest multi-stage one. The bench reads the env var
    # to size its vectors to the DUT.
    monkeypatch.setenv("DAU_SORTER_CAPACITY", str(capacity))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_bitonic_sorter.sv",),
        hdl_toplevel="dau_bitonic_sorter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_bitonic_sorter_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": capacity},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_range_partitioner_non_power_of_two_partitions(tmp_path: Path) -> None:
    # 3 partitions (2 splitters): exercises the decode's non-power-of-two
    # destination width; the N-agnostic bench tests run, the N==4 ones skip
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_range_partitioner.sv",),
        hdl_toplevel="dau_range_partitioner",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_range_partitioner_tb",
        tmp_path=tmp_path,
        parameters={"NUM_PARTITIONS": 3},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_row_predicate_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_row_predicate_filter.sv"),
        hdl_toplevel="dau_row_predicate_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_predicate_filter_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_normal_cdf_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    """The rendered CDF core against its model, which is correctly rounded
    over every representable input."""
    from dau_core.normal_cdf_generator import NormalCdfCoreGenerator

    generator = NormalCdfCoreGenerator()
    source = generator.render().write(tmp_path / "rendered")
    _run_cocotb_verilator(
        sources=(source,),
        hdl_toplevel=generator.module,
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_normal_cdf_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("core_name", ["fixed-point-exp", "fixed-point-exp-light"])
def test_fixed_point_exp_runs_real_cocotb_against_systemverilog(tmp_path: Path, core_name: str, monkeypatch) -> None:
    """Each registered operating point against the model it renders from.

    Driven off the registry rather than a hardcoded pair, so a third point
    is covered by adding an entry -- and so the bench can never test a
    datapath the registry does not actually build.
    """
    from dau_core.registry import loaded_cores

    monkeypatch.setenv("DAU_EXP_CORE", core_name)
    definition = loaded_cores()[core_name]
    source = definition.render(into=tmp_path / "rendered")
    _run_cocotb_verilator(
        sources=(source,),
        hdl_toplevel=definition.module,
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_fixed_point_exp_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("memory_backed", [True, False])
@pytest.mark.parametrize(
    ("trees", "depth", "features", "feature_bits", "slots", "feature_field"),
    [(5, 3, 6, 8, 1, 1), (4, 2, 28, 16, 4, 2)],
)
def test_tree_ensemble_runs_real_cocotb_against_systemverilog(
    tmp_path: Path, monkeypatch, memory_backed: bool, trees: int, depth: int, features: int, feature_bits: int, slots: int, feature_field: int
) -> None:
    """Small shapes of both variants against the golden: an odd tree count
    (the adder tree's carried operand) on a 128-bit beat, its features inside
    the quad row, and the 28 16-bit features behind a key and a value that
    fill a 512-bit row."""
    from dau_core.tree_ensemble import TreeEnsembleShape
    from dau_core.tree_ensemble_generator import TreeEnsembleCoreGenerator

    shape = TreeEnsembleShape(trees=trees, depth=depth, features=features, feature_bits=feature_bits, leaf_bits=10)
    generator = TreeEnsembleCoreGenerator(shape=shape, memory_backed=memory_backed, slots=slots, feature_field=feature_field, seed=depth)
    monkeypatch.setenv("DAU_TREE_ENSEMBLE_GENERATOR", generator.model_dump_json())
    source = generator.render().write(tmp_path / "rendered")
    _run_cocotb_verilator(
        sources=(source,),
        hdl_toplevel=generator.module,
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_tree_ensemble_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_fixed_point_ln_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    """The rendered ln core against the model it renders from, with zero
    tolerance -- the model's own 1 ULP deviation from the mathematics is a
    separate, measured question."""
    from dau_core.registry import loaded_cores

    definition = loaded_cores()["fixed-point-ln"]
    source = definition.render(into=tmp_path / "rendered")
    _run_cocotb_verilator(
        sources=(source,),
        hdl_toplevel=definition.module,
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_fixed_point_ln_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_fixed_point_divide_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_fixed_point_divide.sv",),
        hdl_toplevel="dau_fixed_point_divide",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_fixed_point_divide_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_datetime_format_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    """The core shipped with no bench at all: its only test read constants out
    of the SystemVerilog and exercised the Python golden, so the module was
    never instantiated and its measured resource number described an
    unverified design."""
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_datetime_format.sv",),
        hdl_toplevel="dau_datetime_format",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_datetime_format_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_fixed_point_sqrt_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_fixed_point_sqrt.sv",),
        hdl_toplevel="dau_fixed_point_sqrt",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_fixed_point_sqrt_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_row_map_alu_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_map_alu_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_row_map_alu.sv"),
        hdl_toplevel="dau_row_map_alu",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_map_alu_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_row_unpack_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_row_unpack.sv",),
        hdl_toplevel="dau_row_unpack",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_unpack_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("num_partitions", "record_input"), [(4, 0), (8, 0), (4, 1), (8, 1)])
def test_key_mask_dispatcher_routes_n_word_records(tmp_path: Path, num_partitions: int, record_input: int) -> None:
    # record_input=1 is the whole-record framing the gearbox feeds: the bus is
    # one record wide, so the router takes a record per cycle instead of one
    # word per cycle
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_records_tb",
        tmp_path=tmp_path,
        parameters={
            "NUM_PARTITIONS": num_partitions,
            "RECORD_WORDS": 3,
            "RECORD_INPUT": record_input,
            **({"IN_WIDTH": 192} if record_input else {}),
        },
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_key_mask_dispatcher_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_key_mask_dispatcher_wide_front_runs_real_cocotb(tmp_path: Path) -> None:
    # IN_WIDTH=128 (the rows/cycle axis): one whole quad row per input beat;
    # the shared front sustains 1 row/cycle on mask-distributed keys
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_wide_tb",
        tmp_path=tmp_path,
        parameters={"IN_WIDTH": 128},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("in_width", "num_partitions"), [(256, 4), (512, 4), (512, 8)])
def test_key_mask_dispatcher_multi_row_runs_real_cocotb(tmp_path: Path, in_width: int, num_partitions: int) -> None:
    # IN_WIDTH=256/512 (2/4 quad rows per beat, the width-tier catalog):
    # parallel per-lane routing, first-pending conflict arbitration, the
    # all-ones PAD ROW dropped at the front
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_multi_tb",
        tmp_path=tmp_path,
        parameters={"IN_WIDTH": in_width, "NUM_PARTITIONS": num_partitions},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("in_width", "num_partitions"), [(256, 2), (256, 4), (512, 4), (512, 8)])
def test_stride_distributor_runs_real_cocotb(tmp_path: Path, in_width: int, num_partitions: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_stride_distributor.sv",),
        hdl_toplevel="dau_stride_distributor",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_stride_distributor_tb",
        tmp_path=tmp_path,
        parameters={"IN_WIDTH": in_width, "NUM_PARTITIONS": num_partitions},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("in_width", "num_partitions"), [(64, 4), (128, 4), (128, 8)])
def test_key_mask_dispatcher_hash_runs_real_cocotb(tmp_path: Path, in_width: int, num_partitions: int) -> None:
    # MODE=HASH: dest = the top log2(N) bits of key * 0x9E3779B9, the mode
    # for keys the host did not choose (MASK collapses strided keys)
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_hash_tb",
        tmp_path=tmp_path,
        parameters={"IN_WIDTH": in_width, "MODE": 2, "NUM_PARTITIONS": num_partitions},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_key_mask_dispatcher_exact_branch_wide_runs_real_cocotb(tmp_path: Path) -> None:
    # MODE=EXACT_BRANCH at the wide front, NUM_PARTITIONS=3 (no power-of-two):
    # dest = key - 1, out-of-range keys dropped at the router for zero lane
    # cycles — the q19 disjunct-branch fan-out
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_exact_tb",
        tmp_path=tmp_path,
        parameters={"IN_WIDTH": 128, "MODE": 1, "NUM_PARTITIONS": 3},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_key_mask_dispatcher_exact_branch_narrow_runs_real_cocotb(tmp_path: Path) -> None:
    # the same exact-branch mode on the two-beat narrow front
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_mask_dispatcher.sv",),
        hdl_toplevel="dau_key_mask_dispatcher",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_mask_dispatcher_exact_tb",
        tmp_path=tmp_path,
        parameters={"MODE": 1, "NUM_PARTITIONS": 3},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_row_unpack_wide_quad_stream_runs_real_cocotb(tmp_path: Path) -> None:
    # OUT_WIDTH=128 (the rows/cycle axis): one whole quad row per output beat,
    # sustaining 1 row/cycle where the 64-bit framing serializes 2 beats/row
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_row_unpack.sv",),
        hdl_toplevel="dau_row_unpack",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_unpack_wide_tb",
        tmp_path=tmp_path,
        parameters={"OUT_WIDTH": 128},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
def test_row_unpack_multi_slot_beats_run_real_cocotb(tmp_path: Path, monkeypatch, slots: int) -> None:
    # SLOTS = OUT_WIDTH/128 whole quad rows per beat, fed by SLOTS packed rows
    # per input beat -- what lets a packed feed drive a SLOTS-wide lane. SLOTS=1
    # is included so this generic bench is known to AGREE with the directed
    # 128-bit one, not merely to run.
    #
    # The env var tells the bench how to lay out a beat; `parameters` tells
    # verilator how to elaborate. Nothing enforces that they agree, so both are
    # derived from the same pytest parameter.
    monkeypatch.setenv("DAU_UNPACK_SLOTS", str(slots))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_row_unpack.sv",),
        hdl_toplevel="dau_row_unpack",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_unpack_slots_tb",
        tmp_path=tmp_path,
        parameters={"OUT_WIDTH": slots * 128},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 8])
def test_row_unpack_reads_each_batch_in_the_layout_it_names(tmp_path: Path, monkeypatch, slots: int) -> None:
    # LAYOUTS = 2: two sets of field descriptors, one picked per batch
    monkeypatch.setenv("DAU_UNPACK_SLOTS", str(slots))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_row_unpack.sv",),
        hdl_toplevel="dau_row_unpack",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_unpack_layouts_tb",
        tmp_path=tmp_path,
        parameters={"OUT_WIDTH": slots * 128, "LAYOUTS": 2},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_keyed_predicate_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_int32_keyed_predicate_filter.sv"),
        hdl_toplevel="dau_int32_keyed_predicate_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_int32_keyed_predicate_filter_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_keyed_map_alu_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_map_alu_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_int32_keyed_map_alu.sv"),
        hdl_toplevel="dau_int32_keyed_map_alu",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_int32_keyed_map_alu_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_field_sum_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_field_sum_aggregation.sv",),
        hdl_toplevel="dau_field_sum_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_field_sum_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
@pytest.mark.parametrize("pipeline_depth", [1, 2, 3, 4])
def test_wide_row_predicate_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int, pipeline_depth: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_wide_row_predicate_filter.sv"),
        hdl_toplevel="dau_wide_row_predicate_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_row_predicate_filter_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots, "PIPELINE_DEPTH": pipeline_depth},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
@pytest.mark.parametrize("pipeline_depth", [1, 3])
def test_wide_row_predicate_select_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int, pipeline_depth: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_wide_row_predicate_select.sv"),
        hdl_toplevel="dau_wide_row_predicate_select",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_row_predicate_select_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots, "PIPELINE_DEPTH": pipeline_depth},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
@pytest.mark.parametrize("pipeline_depth", [1, 2, 3, 4])
def test_wide_row_map_alu_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int, pipeline_depth: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_map_alu_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_wide_row_map_alu.sv"),
        hdl_toplevel="dau_wide_row_map_alu",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_row_map_alu_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots, "PIPELINE_DEPTH": pipeline_depth},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
def test_wide_field_sum_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_wide_field_sum_aggregation.sv",),
        hdl_toplevel="dau_wide_field_sum_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_field_sum_aggregation_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("slots", "k"), [(1, 8), (2, 8), (4, 8), (8, 8), (4, 1), (4, 16)])
def test_wide_streaming_top_k_runs_real_cocotb_against_systemverilog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slots: int, k: int) -> None:
    # the K-agnostic bench reads the env var to size its expectations to the DUT
    monkeypatch.setenv("DAU_TOP_K", str(k))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_wide_streaming_top_k.sv",),
        hdl_toplevel="dau_wide_streaming_top_k",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_streaming_top_k_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots, "K": k},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("capacity", [2, 8, 64, 1024])
def test_streaming_merge_sorter_runs_real_cocotb_against_systemverilog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capacity: int) -> None:
    # the bench reads the env var to size its streams and its golden to the DUT
    monkeypatch.setenv("DAU_SORT_CAPACITY", str(capacity))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_streaming_merge_sorter.sv",),
        hdl_toplevel="dau_streaming_merge_sorter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_streaming_merge_sorter_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": capacity},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("fan_in", [2, 8, 32])
def test_run_merge_tree_runs_real_cocotb_against_systemverilog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fan_in: int) -> None:
    # the bench reads the env var to drive as many inputs as the DUT has
    monkeypatch.setenv("DAU_MERGE_FAN_IN", str(fan_in))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_run_merge_tree.sv",),
        hdl_toplevel="dau_run_merge_tree",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_run_merge_tree_tb",
        tmp_path=tmp_path,
        parameters={"FAN_IN": fan_in},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("data_width", "capacity", "fan_in"), [(512, 8, 4), (512, 4, 2), (128, 8, 4), (256, 16, 8), (512, 64, 8)])
def test_sort_engine_runs_real_cocotb_against_systemverilog(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, data_width: int, capacity: int, fan_in: int
) -> None:
    # the bench reads the env vars to size its tables and expected passes to the DUT
    monkeypatch.setenv("DAU_SORT_CAPACITY", str(capacity))
    monkeypatch.setenv("DAU_MERGE_FAN_IN", str(fan_in))
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_streaming_merge_sorter.sv",
            DAU_HDL_INCLUDE_DIR / "dau_run_merge_tree.sv",
            DAU_HDL_INCLUDE_DIR / "dau_axi_run_reader.sv",
            DAU_HDL_INCLUDE_DIR / "dau_axi_row_writer.sv",
            DAU_HDL_INCLUDE_DIR / "dau_sort_engine.sv",
            Path(str(DAU_AXI_RAM_SIM_SV)),
            _SV_TB_DIR / "dau_sort_engine_sim.sv",
        ),
        hdl_toplevel="dau_sort_engine_sim",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_sort_engine_tb",
        tmp_path=tmp_path,
        parameters={"DATA_WIDTH": data_width, "CAPACITY": capacity, "FAN_IN": fan_in},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
def test_wide_group_table_sum_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_wide_group_table_sum.sv",),
        hdl_toplevel="dau_wide_group_table_sum",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_group_table_sum_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize(("slots", "max_groups"), [(1, 1024), (2, 1024), (4, 1024), (8, 1024), (4, 300)])
def test_wide_grouped_field_sum_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int, max_groups: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_wide_grouped_field_sum_aggregation.sv"),
        hdl_toplevel="dau_wide_grouped_field_sum_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_grouped_field_sum_aggregation_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots, "MAX_GROUPS": max_groups},
    )


@pytest.mark.parametrize("sum_fields", [0, 2])
@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_grouped_field_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sum_fields: int) -> None:
    monkeypatch.setenv("DAU_SUM_FIELDS", str(sum_fields))
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_grouped_field_aggregation.sv",),
        hdl_toplevel="dau_grouped_field_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_grouped_field_aggregation_tb",
        tmp_path=tmp_path,
        parameters={"SUM_FIELDS": sum_fields},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_grouped_field_sum_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_grouped_field_sum_aggregation.sv",),
        hdl_toplevel="dau_grouped_field_sum_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_grouped_field_sum_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_key_membership_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_membership_filter.sv",),
        hdl_toplevel="dau_key_membership_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_membership_filter_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("slots", [1, 2, 4, 8])
def test_wide_key_membership_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path, slots: int) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_wide_key_membership_filter.sv",),
        hdl_toplevel="dau_wide_key_membership_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_wide_key_membership_filter_tb",
        tmp_path=tmp_path,
        parameters={"SLOTS": slots, "KEY_SPACE": 4096},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_key_membership_filter_single_word_bitmap_runs_real_cocotb(tmp_path: Path) -> None:
    # KEY_SPACE=64 is the WORDS==1 corner: a single-word bitmap (AWIDTH forced
    # to 1, the LOAD phase closing out from S_ARM without entering S_LOAD)
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_key_membership_filter.sv",),
        hdl_toplevel="dau_key_membership_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_key_membership_filter_single_word_tb",
        tmp_path=tmp_path,
        parameters={"KEY_SPACE": 64},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_broadcast_hash_join_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_broadcast_hash_join.sv",),
        hdl_toplevel="dau_broadcast_hash_join",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_broadcast_hash_join_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_broadcast_hash_join_small_key_space_runs_real_cocotb(tmp_path: Path) -> None:
    # KEY_SPACE=64 is a small direct-mapped table (AWIDTH=6): the clear sweep,
    # the boundary keys, and the out-of-range reject exercised in real RTL at a
    # non-default parameter. The KEY_SPACE-agnostic bench reads the env var to
    # size its keys to the DUT.
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_broadcast_hash_join.sv",),
        hdl_toplevel="dau_broadcast_hash_join",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_broadcast_hash_join_small_tb",
        tmp_path=tmp_path,
        parameters={"KEY_SPACE": 64},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_axi_bar_noc_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_axi_burst_reader.sv",
            DAU_HDL_INCLUDE_DIR / "dau_axi_record_writer.sv",
            DAU_HDL_INCLUDE_DIR / "dau_axi_write_mux.sv",
            DAU_HDL_INCLUDE_DIR / "dau_stream_broadcast.sv",
            DAU_HDL_INCLUDE_DIR / "dau_pair_key_filter.sv",
            DAU_HDL_INCLUDE_DIR / "dau_bar_aggregation.sv",
            Path(str(DAU_AXI_RAM_SIM_SV)),
            _bar_noc_sim_sv(tmp_path),
        ),
        hdl_toplevel="dau_axi_bar_noc_sim",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_axi_bar_noc_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_axi_sort_noc_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    # partition -> local sort -> concat: the sorted-scan NoC composition
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_axi_burst_reader.sv",
            DAU_HDL_INCLUDE_DIR / "dau_axi_record_writer.sv",
            DAU_HDL_INCLUDE_DIR / "dau_axi_write_mux.sv",
            DAU_HDL_INCLUDE_DIR / "dau_range_partitioner.sv",
            DAU_HDL_INCLUDE_DIR / "dau_bitonic_sorter.sv",
            Path(str(DAU_AXI_RAM_SIM_SV)),
            _sort_noc_sim_sv(tmp_path),
        ),
        hdl_toplevel="dau_axi_sort_noc_sim",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_axi_sort_noc_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_grouped_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_grouped_aggregation.sv",),
        hdl_toplevel="dau_grouped_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_grouped_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_map_alu_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_map_alu_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_int32_map_alu.sv"),
        hdl_toplevel="dau_int32_map_alu",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_int32_map_alu_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_predicate_filter_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_int32_predicate_filter.sv"),
        hdl_toplevel="dau_int32_predicate_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_int32_predicate_filter_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_record_batch_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(
            DAU_HDL_INCLUDE_DIR / "dau_aggregation_pkg.sv",
            DAU_HDL_INCLUDE_DIR / "dau_record_batch_aggregation.sv",
        ),
        hdl_toplevel="dau_record_batch_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_record_batch_aggregation_tb",
        tmp_path=tmp_path,
    )


# non-fatal, but these two classes mean "this will not synthesize" and are
# promoted to hard errors. Verified to break nothing in the current RTL.
# The include path is not optional: a core that `includes types.svh does not
# compile without it, and Verilator does not search the including file's own
# directory.
# One C++ file per model. Verilator splits a large model and then builds it
# through a precompiled header, and the verilator package CI installs passes
# that header to the compiler as an input file (its `-include` flag is empty),
# so every bench large enough to split failed to compile there: the 1024-row
# merge sorter, the 32-input merge tree and the sort engine. Unsplit, a model
# builds without the header on any install.
VERILATOR_BUILD_ARGS = (
    "--timing",
    "-Wno-fatal",
    "-Werror-USERFATAL",
    "-Werror-SELRANGE",
    "-Werror-MULTIDRIVEN",
    "--output-split",
    "0",
    f"-I{DAU_HDL_INCLUDE_DIR}",
)


def _run_cocotb_verilator(*, sources: tuple[Path, ...], hdl_toplevel: str, test_module: str, tmp_path: Path, parameters=None) -> None:
    # one canonical cocotb-on-Verilator flag set for every functional bench
    cocotb_integration = pytest.importorskip("dau_sim.integrations.cocotb", reason="dau-sim cocotb integration not installed")
    cocotb_integration.run_cocotb_testbench(
        sources=sources,
        hdl_toplevel=hdl_toplevel,
        test_module=test_module,
        build_dir=tmp_path / hdl_toplevel,
        results_xml=tmp_path / f"{hdl_toplevel}-cocotb-results.xml",
        build_args=VERILATOR_BUILD_ARGS,
        parameters=parameters,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_scratchpad_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_scratchpad.sv",),
        hdl_toplevel="dau_scratchpad",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_scratchpad_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_scratchpad_capacity_sixteen(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a tiny arena: the grant boundary sits within easy random reach
    monkeypatch.setenv("DAU_SCRATCHPAD_CAPACITY", "16")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_scratchpad.sv",),
        hdl_toplevel="dau_scratchpad",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_scratchpad_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": 16},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_keyed_state_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_keyed_state.sv",),
        hdl_toplevel="dau_keyed_state",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_keyed_state_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_keyed_state_capacity_eight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a tiny table: collisions and the grant boundary within easy reach
    monkeypatch.setenv("DAU_KEYED_STATE_CAPACITY", "8")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_keyed_state.sv",),
        hdl_toplevel="dau_keyed_state",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_keyed_state_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": 8},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_hash_grouped_aggregation_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_hash_grouped_aggregation.sv",),
        hdl_toplevel="dau_hash_grouped_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_hash_grouped_aggregation_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_hash_grouped_aggregation_capacity_eight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a tiny table: collisions, the overflow boundary, and a short drain scan
    monkeypatch.setenv("DAU_HASH_GROUPED_CAPACITY", "8")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_hash_grouped_aggregation.sv",),
        hdl_toplevel="dau_hash_grouped_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_hash_grouped_aggregation_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": 8},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_hash_grouped_aggregation_capacity_one(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # the declared lower bound: slot zero IS the final slot, so the drain's
    # scan/fold boundary and emit_final coincide
    monkeypatch.setenv("DAU_HASH_GROUPED_CAPACITY", "1")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_hash_grouped_aggregation.sv",),
        hdl_toplevel="dau_hash_grouped_aggregation",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_hash_grouped_aggregation_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": 1},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_session_gap_runs_real_cocotb_against_systemverilog(tmp_path: Path) -> None:
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_session_gap.sv",),
        hdl_toplevel="dau_session_gap",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_session_gap_tb",
        tmp_path=tmp_path,
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
def test_session_gap_capacity_eight(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # a tiny table: collisions, the grant boundary, and a short drain scan
    monkeypatch.setenv("DAU_SESSION_GAP_CAPACITY", "8")
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_session_gap.sv",),
        hdl_toplevel="dau_session_gap",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_session_gap_tb",
        tmp_path=tmp_path,
        parameters={"CAPACITY": 8},
    )


@pytest.mark.skipif(which("verilator") is None, reason="verilator not found")
@pytest.mark.parametrize("field_type", ("int16", "int32", "int64", "q16.16"))
def test_row_predicate_filter_runs_at_every_field_type(field_type: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The 128-bit row is the transport unit and the field TYPE says how many
    fields it carries, so int16 packs eight values per row where int32 packs
    four. int32 is included so this bench is known to agree with the directed
    one, not merely to run; q16.16 is the case the old width parameter could
    not state at all -- 32 bits like int32, a different type, and ordered
    correctly by the same comparator."""
    monkeypatch.setenv("DAU_ROW_PREDICATE_FIELD_TYPE", field_type)
    _run_cocotb_verilator(
        sources=(DAU_HDL_INCLUDE_DIR / "dau_predicate_pkg.sv", DAU_HDL_INCLUDE_DIR / "dau_row_predicate_filter.sv"),
        hdl_toplevel="dau_row_predicate_filter",
        test_module=f"{_COCOTB_BENCH_PREFIX}.dau_row_predicate_filter_width_tb",
        tmp_path=tmp_path,
        # the core's parameter takes the type's ENCODING, which is what a
        # composition resolves a spelling to and what Vivado gets as a generic
        parameters={"FIELD_WIDTH": element_code(field_type)},
    )
