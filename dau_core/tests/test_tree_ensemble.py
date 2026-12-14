"""The tree-ensemble model, its golden, its LOAD image and the generator's
refusals. The HDL against the golden is the cocotb bench's job."""

from __future__ import annotations

import pytest

from dau_core.cores import LoadImageKind
from dau_core.registry import core
from dau_core.tree_ensemble import NO_THRESHOLD, TreeEnsembleModel, TreeEnsembleShape, tree_ensemble_margins
from dau_core.tree_ensemble_generator import TreeEnsembleCoreGenerator

SMALL = TreeEnsembleShape(trees=2, depth=2, features=3, feature_bits=4, leaf_bits=8)


def _small_model() -> TreeEnsembleModel:
    # tree 0: root on feature 0 < 5, then feature 1 < 3 (left) or feature 2 < 9 (right)
    # tree 1: every node on feature 2 < 8
    return TreeEnsembleModel(
        shape=SMALL,
        feature=((0, 1, 2), (2, 2, 2)),
        threshold=((5, 3, 9), (8, 8, 8)),
        leaf=((10, 20, 30, 40), (-1, -2, -3, -4)),
    )


def test_a_row_goes_left_below_its_threshold_and_sums_the_leaves() -> None:
    model = _small_model()
    # tree 0: 4 < 5 left, 2 < 3 left -> leaf 0; tree 1: 8 < 8 is false twice -> leaf 3
    assert model.margin((4, 2, 8)) == 10 - 4
    # tree 0: 5 < 5 is false -> right, then 0 < 9 -> leaf 2; tree 1: 0 < 8 twice -> leaf 0
    assert model.margin((5, 0, 0)) == 30 - 1
    assert tree_ensemble_margins(model, [(4, 2, 8), (5, 0, 0)]) == [6, 29]


def test_the_image_is_the_threshold_then_each_tree_nodes_then_leaves() -> None:
    image = _small_model().image(-7)
    assert len(image) == SMALL.image_entries == 1 + 2 * (3 + 4)
    assert image[0] == -7 & 0xFFFF_FFFF
    assert image[1:4] == ((0 << 16) | 5, (1 << 16) | 3, (2 << 16) | 9)
    assert image[4:8] == (10, 20, 30, 40)
    assert image[11:] == tuple(v & 0xFFFF_FFFF for v in (-1, -2, -3, -4))
    # a new threshold changes the first entry and nothing else
    assert _small_model().image(NO_THRESHOLD)[1:] == image[1:]
    with pytest.raises(ValueError, match="signed 32-bit"):
        _small_model().image(1 << 31)


@pytest.mark.parametrize(
    ("update", "match"),
    [
        ({"feature": ((0, 1, 3), (2, 2, 2))}, "outside"),
        ({"threshold": ((16, 3, 9), (8, 8, 8))}, "threshold"),
        ({"leaf": ((128, 20, 30, 40), (-1, -2, -3, -4))}, "leaf"),
        ({"leaf": ((10, 20, 30), (-1, -2, -3, -4))}, "entries"),
    ],
)
def test_a_model_refuses_values_its_shape_cannot_hold(update, match) -> None:
    with pytest.raises(ValueError, match=match):
        _small_model().replace(**update)


def test_a_shape_refuses_a_margin_wider_than_its_field() -> None:
    with pytest.raises(ValueError, match="margin"):
        TreeEnsembleShape(trees=1024, leaf_bits=24)


def test_a_random_model_is_a_function_of_its_seed() -> None:
    assert TreeEnsembleModel.random(SMALL, 3) == TreeEnsembleModel.random(SMALL, 3)
    assert TreeEnsembleModel.random(SMALL, 3) != TreeEnsembleModel.random(SMALL, 4)


def test_a_padded_model_scores_every_row_the_same() -> None:
    model = TreeEnsembleModel.random(SMALL, 9)
    larger = TreeEnsembleShape(trees=5, depth=4, features=6, feature_bits=8, leaf_bits=12)
    padded = model.padded(larger)
    assert padded.shape == larger
    rows = [[(17 * r + 5 * f) % 16 for f in range(SMALL.features)] for r in range(64)]
    assert tree_ensemble_margins(padded, [[*row, 255, 0, 7] for row in rows]) == tree_ensemble_margins(model, rows)
    with pytest.raises(ValueError, match="depth would shrink"):
        model.padded(SMALL.replace(depth=1))


def test_the_generator_refuses_rows_wider_than_a_beat_and_misplaced_models() -> None:
    with pytest.raises(ValueError, match="do not fit"):
        TreeEnsembleCoreGenerator(shape=TreeEnsembleShape(features=28, feature_bits=16), slots=2)
    with pytest.raises(ValueError, match="from field 3 do not fit"):
        TreeEnsembleCoreGenerator(shape=TreeEnsembleShape(features=28, feature_bits=16), slots=4, feature_field=3)
    with pytest.raises(ValueError, match="baked core of its own shape"):
        TreeEnsembleCoreGenerator(shape=SMALL, slots=1, model=_small_model())
    with pytest.raises(ValueError, match="baked core of its own shape"):
        TreeEnsembleCoreGenerator(shape=SMALL.replace(trees=3), slots=1, memory_backed=False, model=_small_model())


def test_a_baked_core_renders_its_model_and_a_memory_core_a_load_port() -> None:
    baked = TreeEnsembleCoreGenerator(shape=SMALL, slots=1, memory_backed=False, model=_small_model()).render().text
    assert "cfg_load" not in baked and "cfg_threshold" in baked
    assert "THR_1 [TREES][2] = '{'{3, 9}, '{8, 8}}" in baked.replace("4'h", "")
    memory = TreeEnsembleCoreGenerator(shape=SMALL, slots=1).render().text
    # the margin threshold arrives in the image, so the port is gone
    assert "cfg_load" in memory and "THR_" not in memory and "cfg_threshold" not in memory


def test_a_baked_level_is_one_stage_and_a_memory_level_three() -> None:
    baked = TreeEnsembleCoreGenerator(shape=SMALL, slots=1, memory_backed=False)
    memory = TreeEnsembleCoreGenerator(shape=SMALL, slots=1)
    # the leaves, then one stage per adder level (two trees: one)
    assert baked.latency == SMALL.depth + 2
    assert memory.latency == 3 * SMALL.depth + 2


@pytest.mark.parametrize(
    ("name", "depth", "memory_backed"),
    [("tree-ensemble", 6, True), ("tree-ensemble-d4", 4, True), ("tree-ensemble-baked", 6, False), ("tree-ensemble-baked-d4", 4, False)],
)
def test_the_registered_points(name: str, depth: int, memory_backed: bool) -> None:
    definition = core(name)
    generator = definition.generator
    assert isinstance(generator, TreeEnsembleCoreGenerator)
    assert generator.shape == TreeEnsembleShape(trees=100, depth=depth, features=28, feature_bits=16, leaf_bits=18)
    assert generator.memory_backed is memory_backed
    assert generator.feature_field == 2
    assert generator.module == definition.module
    assert definition.load_image is (LoadImageKind.TREE_ENSEMBLE if memory_backed else None)
    assert definition.record_words == 2 * generator.slots
    assert definition.output_record_words == 2
