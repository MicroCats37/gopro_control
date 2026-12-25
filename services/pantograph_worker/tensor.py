"""Conversión de fotograma a tensor y frontera de dispositivo.

El buffer que entrega ``appsink`` es RGB plano (H, W, 3) en uint8. Aquí se
convierte a un tensor CHW en la GPU cuando hay CUDA disponible.

**La frontera de dispositivo es una sola y se resuelve al arrancar**:
``auto|cpu|cuda`` se traducen a un ``DeviceContext`` y a partir de ahí todo
usa el mismo dispositivo. ``auto`` baja a CPU si no hay CUDA; ``cuda``
explícito, si no está disponible, es un error con remedy —nunca una bajada
silenciosa—.

``RawFrameTensorizer`` es el **único** punto que convierte bytes RGB en
tensor y lo lleva al dispositivo. Los algoritmos reciben un tensor ya
colocado y no contienen ninguna rama por dispositivo.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable

from services.pantograph_worker.contracts import RawFrame

DEFAULT_DEVICE = "cuda"
DEVICE_CHOICES = ("auto", "cpu", "cuda")


class TensorBackendUnavailableError(RuntimeError):
    """PyTorch (o NumPy) no está disponible en este entorno."""


class DeviceUnavailableError(RuntimeError):
    """Se pidió un dispositivo que no está disponible en este equipo."""


@dataclass(frozen=True)
class DeviceContext:
    """Dispositivo resuelto: lo que se pidió y lo que se va a usar."""

    requested: str
    device: str

    @property
    def is_cuda(self) -> bool:
        return self.device.startswith("cuda")

    def to_dict(self) -> dict:
        return {"requested": self.requested, "device": self.device}


def cuda_is_available() -> bool:
    """¿Hay CUDA usable? Sin PyTorch o sin GPU, la respuesta es que no."""

    try:
        import torch  # noqa: PLC0415 - import opcional y perezoso
    except ImportError:  # pragma: no cover - depende del entorno
        return False

    try:
        return bool(torch.cuda.is_available())
    except (RuntimeError, AssertionError):  # pragma: no cover - depende del entorno
        return False


def resolve_device_context(
    requested: str = "auto",
    *,
    cuda_available: bool | None = None,
) -> DeviceContext:
    """Resuelve ``auto|cpu|cuda`` en un ``DeviceContext``.

    - ``auto``: CUDA si está disponible; si no, CPU.
    - ``cpu``: siempre CPU.
    - ``cuda``: CUDA, o un error que dice qué hacer. No se baja a CPU en
      silencio: un despliegue que cree estar en la GPU y esté en la CPU es
      un fallo silencioso.

    ``cuda_available`` es la costura de prueba: con ella se puede comprobar
    el comportamiento sin GPU ni PyTorch.
    """

    choice = (requested or "auto").strip().lower()

    if choice not in DEVICE_CHOICES:
        raise ValueError(
            f"dispositivo no soportado: {requested!r} "
            f"(use {', '.join(DEVICE_CHOICES)})"
        )

    available = cuda_is_available() if cuda_available is None else cuda_available

    if choice == "cpu":
        return DeviceContext(requested=choice, device="cpu")

    if choice == "cuda":
        if not available:
            raise DeviceUnavailableError(
                "se pidió CUDA y no está disponible: instala PyTorch con CUDA "
                "en la AGX o arranca con el dispositivo 'cpu'"
            )
        return DeviceContext(requested=choice, device="cuda")

    return DeviceContext(requested=choice, device="cuda" if available else "cpu")


class RawFrameTensorizer:
    """Convierte un ``RawFrame`` en un tensor ya colocado en el dispositivo.

    Es el único punto que traduce bytes RGB a tensor. Los algoritmos
    reciben el tensor listo y no saben nada del dispositivo, así que el
    mismo código corre en CPU y en CUDA.
    """

    def __init__(
        self,
        context: DeviceContext | None = None,
        *,
        device: str | None = None,
        converter: Callable[..., Any] | None = None,
    ) -> None:
        self._context = context or resolve_device_context(device or "auto")
        self._converter = converter or buffer_to_tensor

    @property
    def context(self) -> DeviceContext:
        return self._context

    def to_tensor(self, frame: RawFrame):
        """Tensor CHW uint8 con el fotograma, en el dispositivo resuelto."""

        return self._converter(
            frame.data,
            frame.width,
            frame.height,
            channels=frame.channels,
            device=self._context.device,
        )

    __call__ = to_tensor


def _import_torch() -> Any:
    try:
        import torch  # noqa: PLC0415 - import opcional y perezoso
    except ImportError as exc:  # pragma: no cover - depende del entorno
        raise TensorBackendUnavailableError(
            "PyTorch no está instalado: el worker necesita torch con CUDA."
        ) from exc

    return torch


def resolve_device(preferred: str | None = None) -> str:
    """Dispositivo a usar: fachada de la frontera explícita.

    Mantiene el comportamiento de siempre —por defecto CUDA y, si no está,
    CPU— para no romper a quien ya la llama. La frontera explícita es
    ``resolve_device_context``: allí ``auto`` baja a CPU y ``cuda`` sin CUDA
    avisa en vez de bajar en silencio.
    """

    torch = _import_torch()
    candidate = preferred or DEFAULT_DEVICE

    if candidate.startswith("cuda"):
        try:
            return resolve_device_context("cuda").device
        except DeviceUnavailableError:
            return "cpu"

    return resolve_device_context(candidate).device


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
