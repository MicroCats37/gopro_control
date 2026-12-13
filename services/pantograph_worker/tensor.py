"""Conversión de fotograma GStreamer a tensor de PyTorch.

El buffer que entrega ``appsink`` es RGB plano (H, W, 3) en uint8. Aquí se
convierte a un tensor CHW en la GPU cuando hay CUDA disponible.
"""

from __future__ import annotations

from typing import Any

DEFAULT_DEVICE = "cuda"


class TensorBackendUnavailableError(RuntimeError):
    """PyTorch (o NumPy) no está disponible en este entorno."""


def _import_torch() -> Any:
    try:
        import torch  # noqa: PLC0415 - import opcional y perezoso
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise TensorBackendUnavailableError(
            "PyTorch no está instalado: el worker necesita torch con CUDA."
        ) from exc

    return torch


def resolve_device(preferred: str | None = None) -> str:
    """Devuelve el dispositivo a usar, prefiriendo CUDA si está disponible."""

    torch = _import_torch()
    candidate = preferred or DEFAULT_DEVICE

    if candidate.startswith("cuda") and not torch.cuda.is_available():
        return "cpu"

    return candidate


def buffer_to_tensor(
    data: bytes,
    width: int,
    height: int,
    *,
    channels: int = 3,
    device: str | None = None,
):
    """Convierte un buffer RGB plano en un tensor CHW uint8.

    La copia es obligatoria: ``bytes`` es de sólo lectura y PyTorch avisa (y
    a veces se niega) sobre tensores que comparten memoria con un buffer no
    escribible.
    """

    torch = _import_torch()

    try:
        import numpy as np  # noqa: PLC0415 - import opcional y perezoso
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise TensorBackendUnavailableError(
            "NumPy no está instalado: el worker necesita numpy."
        ) from exc

    expected = height * width * channels
    if len(data) < expected:
        raise ValueError(
            f"el fotograma es corto: {len(data)} bytes para {expected} esperados"
        )

    array = np.frombuffer(data, dtype=np.uint8, count=expected)
    array = array.reshape(height, width, channels).copy()

    tensor = torch.from_numpy(array).permute(2, 0, 1).contiguous()
    target = resolve_device(device)

    if target.startswith("cuda"):
        return tensor.to(target, non_blocking=True)

    return tensor


def tensor_to_numpy(tensor):
    """Devuelve el tensor CHW uint8 como array HWC uint8 en CPU."""

    try:
        import numpy as np  # noqa: PLC0415 - import opcional y perezoso
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise TensorBackendUnavailableError(
            "NumPy no está instalado: el worker necesita numpy."
        ) from exc

    array = tensor.detach().to("cpu").contiguous()
    return array.permute(1, 2, 0).numpy().copy()
