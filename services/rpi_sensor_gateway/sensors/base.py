"""Base común de los sensores del gateway.

Un sensor del gateway es un hilo de lectura que mantiene el último estado
conocido y expone:

* :meth:`status` -> estado detallado para los endpoints ``/health``,
  ``/gnss/status`` y ``/imu/status``.
* :meth:`fix` -> el fix de posición (solo los GNSS).
* :meth:`timestamp` -> ``(utc_ns, source_timestamp)`` del sensor, o ``None``.

Ningún sensor lanza excepciones hacia el lazo de muestreo: si un sensor falla,
el servicio sigue publicando telemetría con el resto de fuentes.
"""

from __future__ import annotations

import threading
from typing import Any, Dict, Optional, Tuple

__all__ = ["SensorBase"]


class SensorBase:
    """Clase base de los sensores."""

    #: Identificador estable del sensor (``zed_f9r``, ``neo_m8p``, ``icm20948``).
    name = "base"

    def __init__(self) -> None:
        self._stop = threading.Event()
        self._thread: Optional[threading.Thread] = None
        self._error: Optional[str] = None
        self._started_at: Optional[float] = None

    # ------------------------------------------------------------------
    # Ciclo de vida
    # ------------------------------------------------------------------

    def start(self) -> None:
        """Arranca el hilo de lectura (idempotente)."""

        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._thread_main,
            name="sensor-%s" % self.name,
            daemon=True,
        )
        self._thread.start()

    def stop(self) -> None:
        """Pide al hilo de lectura que termine."""

        self._stop.set()
        thread = self._thread
        if thread is not None and thread.is_alive():
            thread.join(timeout=3.0)
        self._thread = None

    def _thread_main(self) -> None:  # pragma: no cover - punto de extensión
        raise NotImplementedError

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    # ------------------------------------------------------------------
    # API pública
    # ------------------------------------------------------------------

    def fix(self) -> Optional[Dict[str, Any]]:
        """Último fix de posición válido del sensor, o ``None``."""

        return None

    def timestamp(self) -> Optional[Tuple[int, Any]]:
        """``(utc_ns, source_timestamp)`` del sensor, o ``None``."""

        return None

    def status(self) -> Dict[str, Any]:
        """Estado detallado del sensor."""

        return {
            "name": self.name,
            "available": False,
            "running": self.running,
            "error": self._error,
        }

    # ------------------------------------------------------------------
    # Utilidades internas
    # ------------------------------------------------------------------

    def _set_error(self, exc: BaseException) -> None:
        self._error = "%s: %s" % (type(exc).__name__, exc)
