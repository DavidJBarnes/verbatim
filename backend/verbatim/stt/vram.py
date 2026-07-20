"""VRAM budgeting for the single-RTX-2070 (8GB) contract.

Two guarantees are enforced at startup:

1. The device physically has enough free VRAM to hold both models.
2. The *measured* total resident model VRAM stays under a configurable ceiling
   (default 7.2GB), leaving headroom on the 8GB card.

The raw device probe (``torch.cuda``) is injected so tests drive the budgeting
logic with synthetic measurements; the real probe lives in
:func:`torch_vram_probe` and is excluded from coverage.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

from verbatim.core.logging import get_logger

log = get_logger("verbatim.stt.vram")

# A probe returns (free_gb, total_gb) for the active CUDA device.
VramProbe = Callable[[], "tuple[float, float]"]


class VramBudgetError(RuntimeError):
    """Raised when models do not fit the device or exceed the ceiling."""


@dataclass
class ModelVram:
    """Measured resident VRAM for a single loaded model."""

    name: str
    gb: float


def assert_device_fits(required_gb: float, probe: VramProbe) -> tuple[float, float]:
    """Assert the CUDA device has at least ``required_gb`` free VRAM.

    Returns the ``(free_gb, total_gb)`` reported by the probe.

    Raises:
        VramBudgetError: if free VRAM is insufficient.
    """
    free_gb, total_gb = probe()
    log.info("vram_device", free_gb=round(free_gb, 3), total_gb=round(total_gb, 3))
    if free_gb < required_gb:
        raise VramBudgetError(
            f"Insufficient VRAM: need {required_gb:.2f}GB free, device reports "
            f"{free_gb:.2f}GB free of {total_gb:.2f}GB. Verbatim requires an "
            f"RTX 2070-class GPU with the models fitting in budget."
        )
    return free_gb, total_gb


def assert_models_fit(models: list[ModelVram], ceiling_gb: float) -> float:
    """Assert total measured model VRAM is within ``ceiling_gb``.

    Logs each model's measured footprint and the total.

    Returns:
        The total measured GB.

    Raises:
        VramBudgetError: if the total exceeds the ceiling.
    """
    total = 0.0
    for m in models:
        log.info("vram_model", model=m.name, gb=round(m.gb, 3))
        total += m.gb
    log.info("vram_total", total_gb=round(total, 3), ceiling_gb=ceiling_gb)
    if total > ceiling_gb:
        raise VramBudgetError(
            f"Model VRAM {total:.2f}GB exceeds the configured ceiling "
            f"{ceiling_gb:.2f}GB. Reduce model size / compute_type or raise "
            f"VRAM_CEILING_GB (bounded by the 8GB card)."
        )
    return total


def torch_vram_probe() -> tuple[float, float]:  # pragma: no cover - needs a GPU
    """Return ``(free_gb, total_gb)`` for the active CUDA device via torch."""
    import torch

    if not torch.cuda.is_available():
        raise VramBudgetError("CUDA is not available; Verbatim requires a GPU.")
    free_bytes, total_bytes = torch.cuda.mem_get_info()
    gib = 1024**3
    return free_bytes / gib, total_bytes / gib
