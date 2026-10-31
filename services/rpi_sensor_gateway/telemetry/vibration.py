"""Estadísticas de ventana para el ICM-20948 (sensor de vibración).

El ICM se lee en crudo y se publica **tal cual** (valores ``raw``), sin
filtrar ni perder información. Sobre esa misma serie se calcula un resumen
estadístico de la ventana temporal reciente, que es lo que consume la IA de
deteccion de chispas en la AGX.

Se calculan, sobre el eje Z (la dirección de vibración de interés):

* ``accel_z_mean``: media aritmética.
* ``accel_z_rms``: valor cuadrático medio (raíz de la media de cuadrados).
* ``accel_z_peak``: máximo absoluto.
* ``accel_z_peak_to_peak``: máximo menos mínimo.

**No** se hace ningún análisis espectral (ni FFT, ni PSD, ni bandas): la
fusión temporal y el análisis de frecuencia siguen siendo trabajo de la AGX.
"""

from __future__ import annotations

import math
import time
from collections import deque
from typing import Any, Deque, Dict, Optional, Tuple

__all__ = ["VibrationWindow"]


class VibrationWindow:
    """Ventana deslizante con estadísticas del eje Z del ICM-20948."""

    def __init__(self, window_s: float = 2.0) -> None:
        if window_s <= 0:
            raise ValueError("window_s debe ser positivo")
        self._window_s = float(window_s)
        # (momento, z_g) -> el instante permite descartar lo que sale de la
        # ventana sin depender de la tasa de lectura.
        self._samples: Deque[Tuple[float, float]] = deque()
        self._count = 0
        self._sum = 0.0
        self._sum_sq = 0.0
        self._min = float("inf")
        self._max = float("-inf")

    # ------------------------------------------------------------------
    # Entrada
    # ------------------------------------------------------------------

    def add(self, z_g: float, now: Optional[float] = None) -> None:
        """Añade una muestra del eje Z (en g) a la ventana."""

        if now is None:
            now = time.monotonic()
        z = float(z_g)
        self._samples.append((now, z))
        self._count += 1
        self._sum += z
        self._sum_sq += z * z
        if z < self._min:
            self._min = z
        if z > self._max:
            self._max = z
        self._evict(now)

    def _evict(self, now: float) -> None:
        """Descarta las muestras que han salido de la ventana."""

        limit = now - self._window_s
        while self._samples and self._samples[0][0] < limit:
            _, z = self._samples.popleft()
            self._count -= 1
            self._sum -= z
            self._sum_sq -= z * z
            # Recalcular min/max es caro; solo se rehace si el mínimo o el
            # máximo se han ido de la ventana.
            if z == self._min or z == self._max:
                self._recompute_extremes()

    def _recompute_extremes(self) -> None:
        if not self._samples:
            self._min = float("inf")
            self._max = float("-inf")
            return
        values = [z for _, z in self._samples]
        self._min = min(values)
        self._max = max(values)

    # ------------------------------------------------------------------
    # Salida
    # ------------------------------------------------------------------

    @property
    def sample_count(self) -> int:
        """Número de muestras dentro de la ventana."""

        return len(self._samples)

    @property
    def total_count(self) -> int:
        """Número total de muestras recibidas desde el arranque."""

        return self._count

    def stats(self) -> Dict[str, Any]:
        """Devuelve el resumen estadístico de la ventana."""

        n = len(self._samples)
        if n == 0:
            return {
                "accel_z_mean": None,
                "accel_z_rms": None,
                "accel_z_peak": None,
                "accel_z_peak_to_peak": None,
                "accel_z_unit": "g",
                "raw_available": True,
                "window_s": self._window_s,
                "window_samples": 0,
            }

        mean = self._sum / n
        rms = math.sqrt(self._sum_sq / n)
        peak = max(abs(self._min), abs(self._max))
        peak_to_peak = self._max - self._min

        return {
            "accel_z_mean": round(mean, 6),
            "accel_z_rms": round(rms, 6),
            "accel_z_peak": round(peak, 6),
            "accel_z_peak_to_peak": round(peak_to_peak, 6),
            "accel_z_unit": "g",
            "raw_available": True,
            "window_s": self._window_s,
            "window_samples": n,
        }
