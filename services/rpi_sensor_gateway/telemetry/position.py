"""Selección de la posición publicada.

Regla (fija, sin excepciones):

1. Si el ZED-F9R tiene un fix válido -> ``source = "zed_f9r"``.
2. Si no, y el NEO-M8P tiene un fix válido -> ``source = "neo_m8p_backup"``.
3. Si ninguno -> ``source = "unavailable"`` y ``method = "unavailable"``.

Los datos de **ambos** receptores se publican siempre en ``zed_f9r`` y
``neo_m8p`` respectivamente: la selección afecta solo a ``position``, nunca
descarta información. ``inertial_estimate`` no existe en este servicio.
"""

from __future__ import annotations

import time
from typing import Any, Dict, Optional

from .schema import PositionMethod, PositionQuality, PositionSource

__all__ = [
    "MAX_FIX_AGE_S",
    "build_position",
    "is_valid_fix",
]

#: Antigüedad máxima (s) para considerar que un fix sigue siendo válido.
#:
#: El ZED-F9R de este tren entrega UBX-NAV-PVT cada **~6 s** (medido en
#: hardware: 0,167 Hz), no a 1 Hz. Con un margen de 5 s el fix normal del
#: receptor se descartaba siempre por caducado y la posición publicada
#: acababa siempre en ``unavailable`` aunque el receptor tuviera un fix 3D
#: válido. El margen debe cubrir el periodo real del receptor y seguir
#: descartando un fix congelado.
MAX_FIX_AGE_S = 10.0


def is_valid_fix(fix: Optional[Dict[str, Any]], now: Optional[float] = None) -> bool:
    """Indica si un fix de receptor es utilizable como posición.

    Un fix es válido si:

    * el receptor lo marca como válido (``valid``),
    * la latitud y la longitud están dentro de rango,
    * no está caducado (``age_s`` por debajo de :data:`MAX_FIX_AGE_S`).
    """

    if not fix:
        return False
    if not fix.get("valid"):
        return False

    lat = fix.get("lat")
    lon = fix.get("lon")
    if lat is None or lon is None:
        return False
    try:
        if not (-90.0 <= float(lat) <= 90.0) or not (-180.0 <= float(lon) <= 180.0):
            return False
    except (TypeError, ValueError):
        return False

    age = fix.get("age_s")
    if age is not None:
        if now is None:
            now = time.monotonic()
        try:
            if float(age) > MAX_FIX_AGE_S:
                return False
        except (TypeError, ValueError):
            return False

    return True


def _position_from_fix(
    fix: Dict[str, Any],
    source: PositionSource,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Construye el bloque ``position`` a partir del fix de un receptor."""

    quality = PositionQuality(
        valid=True,
        fix_type=int(fix.get("fix_type", 0) or 0),
        fix_type_name=str(fix.get("fix_type_name", "")),
        num_sv=int(fix.get("num_sv", 0) or 0),
        h_acc_m=fix.get("h_acc_m"),
        v_acc_m=fix.get("v_acc_m"),
        hdop=fix.get("hdop"),
        age_s=fix.get("age_s"),
    )

    return {
        "lat": fix.get("lat"),
        "lon": fix.get("lon"),
        "alt_m": fix.get("alt_m"),
        "speed_mps": fix.get("speed_mps"),
        "heading_deg": fix.get("heading_deg"),
        "source": source.value,
        "method": PositionMethod.DIRECT.value,
        "quality": quality.to_dict(),
    }


def build_position(
    zed_fix: Optional[Dict[str, Any]],
    neo_fix: Optional[Dict[str, Any]],
    now: Optional[float] = None,
) -> Dict[str, Any]:
    """Aplica la regla de selección y devuelve el bloque ``position``."""

    if now is None:
        now = time.monotonic()

    if is_valid_fix(zed_fix, now):
        return _position_from_fix(zed_fix, PositionSource.ZED_F9R, now)

    if is_valid_fix(neo_fix, now):
        return _position_from_fix(neo_fix, PositionSource.NEO_M8P_BACKUP, now)

    return {
        "lat": None,
        "lon": None,
        "alt_m": None,
        "speed_mps": None,
        "heading_deg": None,
        "source": PositionSource.UNAVAILABLE.value,
        "method": PositionMethod.UNAVAILABLE.value,
        "quality": PositionQuality().to_dict(),
    }
