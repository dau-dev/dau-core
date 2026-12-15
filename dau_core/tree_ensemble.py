"""Integer tree ensembles: the model a tree-ensemble core evaluates, its golden and its LOAD image.

Every tree is FULL to ``depth``: node ``n`` of a tree has children ``2n+1``
(taken when ``row[feature[n]] < threshold[n]``) and ``2n+2``, nodes are
numbered breadth first, and after ``depth`` comparisons the walk lands on leaf
``n - (2**depth - 1)``. A shallower tree is padded by giving both children of
a padded node the same value, so the comparison it makes cannot matter.

Features and thresholds are unsigned ``feature_bits`` integers (features
encoded on the host, thresholds mapped through the same encoding, as a
model trained on the encoded columns already is); leaves are signed
``leaf_bits`` integers in whatever fixed point the caller chose, and the
margin is their exact sum. A constant offset (a model's base score) belongs
in the leaves of one tree: integer addition makes that exact.

The core keeps a row whose margin is at least a signed 32-bit threshold and
drops the rest; :data:`NO_THRESHOLD` keeps every row. A calibrated
probability bound is one such threshold, because calibration is monotone.
The threshold is the query's, not the model's, so it travels in the LOAD
image beside the model and a new bound is a reload.
"""

from __future__ import annotations

import random
from collections.abc import Sequence

from .models import CheckedModel

__all__ = (
    "LOAD_ENTRY_BITS",
    "NO_THRESHOLD",
    "TreeEnsembleModel",
    "TreeEnsembleShape",
    "tree_ensemble_margins",
)

#: A LOAD image is a sequence of 32-bit entries: a node is
#: ``feature << 16 | threshold``, a leaf its value in two's complement.
LOAD_ENTRY_BITS = 32
#: The smallest margin threshold: every margin fits 32 signed bits, so a
#: core loaded with it keeps every row.
NO_THRESHOLD = -(1 << (LOAD_ENTRY_BITS - 1))


class TreeEnsembleShape(CheckedModel):
    """The dimensions a core is built for."""

    trees: int = 100
    depth: int = 6
    features: int = 28
    feature_bits: int = 16
    leaf_bits: int = 18

    def model_post_init(self, context) -> None:
        super().model_post_init(context)
        if not 1 <= self.trees <= 1024:
            raise ValueError("trees must be in [1, 1024]")
        if not 1 <= self.depth <= 8:
            raise ValueError("depth must be in [1, 8]")
        if not 1 <= self.features <= 1 << 16:
            raise ValueError("features must be in [1, 65536]: a node names its feature in 16 bits")
        if not 1 <= self.feature_bits <= 16:
            raise ValueError("feature_bits must be in [1, 16]: a node holds its threshold in 16 bits")
        if not 2 <= self.leaf_bits <= LOAD_ENTRY_BITS:
            raise ValueError("leaf_bits must be in [2, 32]")
        if self.margin_bits > 32:
            raise ValueError(f"the margin needs {self.margin_bits} bits, more than the 32-bit field it is written to")

    @property
    def nodes(self) -> int:
        """Internal nodes per tree."""
        return (1 << self.depth) - 1

    @property
    def leaves(self) -> int:
        return 1 << self.depth

    @property
    def margin_bits(self) -> int:
        """Bits of the exact sum of ``trees`` leaves."""
        return self.leaf_bits + (self.trees - 1).bit_length()

    @property
    def image_entries(self) -> int:
        """Entries in a LOAD image: the threshold, then per tree its nodes
        and its leaves."""
        return 1 + self.trees * (self.nodes + self.leaves)


class TreeEnsembleModel(CheckedModel):
    """A full-tree ensemble at one shape: per tree, ``feature`` and
    ``threshold`` for each internal node and ``leaf`` for each leaf."""

    shape: TreeEnsembleShape
    feature: tuple[tuple[int, ...], ...]
    threshold: tuple[tuple[int, ...], ...]
    leaf: tuple[tuple[int, ...], ...]

    def model_post_init(self, context) -> None:
        super().model_post_init(context)
        s = self.shape
        for name, table, width in (("feature", self.feature, s.nodes), ("threshold", self.threshold, s.nodes), ("leaf", self.leaf, s.leaves)):
            if len(table) != s.trees or any(len(row) != width for row in table):
                raise ValueError(f"{name} must be {s.trees} trees of {width} entries")
        if any(not 0 <= f < s.features for tree in self.feature for f in tree):
            raise ValueError(f"a node names a feature outside [0, {s.features})")
        if any(not 0 <= t < 1 << s.feature_bits for tree in self.threshold for t in tree):
            raise ValueError(f"a threshold does not fit {s.feature_bits} unsigned bits")
        low, high = -(1 << (s.leaf_bits - 1)), (1 << (s.leaf_bits - 1)) - 1
        if any(not low <= v <= high for tree in self.leaf for v in tree):
            raise ValueError(f"a leaf does not fit {s.leaf_bits} signed bits")

    @classmethod
    def random(cls, shape: TreeEnsembleShape, seed: int = 0) -> TreeEnsembleModel:
        """Uniform random features, thresholds and leaves: a stand-in model for
        characterization and for benches."""
        rng = random.Random(seed)
        low, high = -(1 << (shape.leaf_bits - 1)), (1 << (shape.leaf_bits - 1)) - 1
        return cls(
            shape=shape,
            feature=tuple(tuple(rng.randrange(shape.features) for _ in range(shape.nodes)) for _ in range(shape.trees)),
            threshold=tuple(tuple(rng.randrange(1 << shape.feature_bits) for _ in range(shape.nodes)) for _ in range(shape.trees)),
            leaf=tuple(tuple(rng.randint(low, high) for _ in range(shape.leaves)) for _ in range(shape.trees)),
        )

    def padded(self, shape: TreeEnsembleShape) -> TreeEnsembleModel:
        """This model at a shape at least as large in every dimension, with the
        same margin on every row: deeper levels compare feature 0 against 0 and
        repeat each leaf below it, and extra trees have zero leaves."""
        s = self.shape
        smaller = [name for name in TreeEnsembleShape.model_fields if getattr(shape, name) < getattr(s, name)]
        if smaller:
            raise ValueError(f"a {s} model does not pad to {shape}: {', '.join(smaller)} would shrink")
        repeat = 1 << (shape.depth - s.depth)
        extra_nodes = (0,) * (shape.nodes - s.nodes)
        empty = (0,) * shape.nodes
        spare = shape.trees - s.trees
        return TreeEnsembleModel(
            shape=shape,
            feature=tuple(tree + extra_nodes for tree in self.feature) + (empty,) * spare,
            threshold=tuple(tree + extra_nodes for tree in self.threshold) + (empty,) * spare,
            leaf=tuple(tuple(v for v in tree for _ in range(repeat)) for tree in self.leaf) + ((0,) * shape.leaves,) * spare,
        )

    def leaf_index(self, tree: int, row: Sequence[int]) -> int:
        node = 0
        for _ in range(self.shape.depth):
            node = 2 * node + (1 if row[self.feature[tree][node]] < self.threshold[tree][node] else 2)
        return node - self.shape.nodes

    def margin(self, row: Sequence[int]) -> int:
        """The exact sum of the leaves ``row`` reaches."""
        if len(row) != self.shape.features:
            raise ValueError(f"a row has {self.shape.features} features, got {len(row)}")
        if any(not 0 <= value < 1 << self.shape.feature_bits for value in row):
            raise ValueError(f"a feature does not fit {self.shape.feature_bits} unsigned bits")
        return sum(self.leaf[t][self.leaf_index(t, row)] for t in range(self.shape.trees))

    def image(self, threshold: int) -> tuple[int, ...]:
        """The LOAD image: the margin ``threshold`` below which a row is
        dropped (two's complement, :data:`NO_THRESHOLD` to keep every row),
        then for each tree its nodes breadth first (``feature << 16 |
        threshold``), then its leaves (two's complement), each an unsigned
        32-bit entry."""
        if not NO_THRESHOLD <= threshold < -NO_THRESHOLD:
            raise ValueError(f"a margin threshold is a signed {LOAD_ENTRY_BITS}-bit integer, got {threshold}")
        mask = (1 << LOAD_ENTRY_BITS) - 1
        entries: list[int] = [threshold & mask]
        for t in range(self.shape.trees):
            entries.extend((f << 16) | th for f, th in zip(self.feature[t], self.threshold[t], strict=True))
            entries.extend(v & mask for v in self.leaf[t])
        return tuple(entries)


def tree_ensemble_margins(model: TreeEnsembleModel, rows: Sequence[Sequence[int]]) -> list[int]:
    """The golden: each row's margin, the exact sum of the leaves it reaches."""
    return [model.margin(row) for row in rows]
