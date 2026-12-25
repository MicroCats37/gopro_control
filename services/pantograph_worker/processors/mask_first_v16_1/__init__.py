"""Canonical mask-first v16.1: port of the validated experiment.

This package is the **canonical** implementation of the v16.1 path: the
mask-first algorithm with ``height_limit=420``, the slope bank, the
proposal runs, the corridor sampling, the robust fit, the rigid upper-line
cache and the contact tracker, ported from the experiment that defined it.

It is **self-contained**: it does not import any other algorithm, neither
publicly nor privately. What it shares with the rest of the worker are the
contracts and the geometry — nothing else.

**What it does not claim.** Being the canonical implementation is not the
same as being validated: this port has not been executed against the
reference yet, so ``provenance.json`` says ``conformant: false`` and
``accuracy_validated: false``, and the 194 ground-truth labels do not exist
yet. The provenance artifact is the single source of truth for those flags,
and the detector reads them from there.

The legacy prototype (``processors.mask_first_legacy``) is a different
algorithm with a different name: it can never be mistaken for this one.
"""

from services.pantograph_worker.processors.mask_first_v16_1.algorithm import (
    ALGORITHM_VERSION,
    DEFAULT_BAND_BOUNDS,
    DEFAULT_HEIGHT_LIMIT,
    GeometryConfig,
    MaskFirstV16Detector,
    load_provenance,
)

__all__ = [
    "ALGORITHM_VERSION",
    "DEFAULT_BAND_BOUNDS",
    "DEFAULT_HEIGHT_LIMIT",
    "GeometryConfig",
    "MaskFirstV16Detector",
    "load_provenance",
]
