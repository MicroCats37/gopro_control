"""Estado de sincronización del reloj de la Raspberry.

La jerarquía de timestamps del gateway es:

1. UTC de un GNSS con fecha/hora válidas (ZED-F9R o NEO-M8P).
2. Reloj del sistema sincronizado por chrony contra la NX/AGX
   (``agx_synced_system``).
3. Reloj en holdover, cuando chrony demuestra que no hay referencia
   (``system_holdover``).

Si no se puede leer ninguna evidencia fiable, se conserva el valor legado
``system`` para no romper consumidores antiguos.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Dict, Optional

__all__ = ["ClockSyncMonitor", "ClockSyncState", "parse_chrony_tracking"]

_LEAP_RE = re.compile(r"^Leap status\s*:\s*(.+)$", re.MULTILINE)
_STRATUM_RE = re.compile(r"^Stratum\s*:\s*(\d+)", re.MULTILINE)
_REFERENCE_RE = re.compile(r"^Reference ID\s*:\s*([0-9A-Fa-f]+)(?:\s*\(([^)]*)\))?", re.MULTILINE)
_OFFSET_RE = re.compile(r"^System time\s*:\s*([-+0-9.eE]+)\s*seconds", re.MULTILINE)
_RMS_RE = re.compile(r"^RMS offset\s*:\s*([-+0-9.eE]+)\s*seconds", re.MULTILINE)


@dataclass(frozen=True)
class ClockSyncState:
    """Foto del estado del reloj para adjuntar a un timestamp de sistema."""

    status: str = "unknown"
    synchronized: bool = False
    timestamp_source: str = "system"
    reference: Optional[str] = None
    reference_id: Optional[str] = None
    stratum: Optional[int] = None
    last_offset_s: Optional[float] = None
    rms_offset_s: Optional[float] = None
    leap_status: Optional[str] = None
    evidence: str = "unavailable"
    checked_at_ns: Optional[int] = None
    tool: str = "chronyc"

    def to_dict(self) -> Dict[str, Any]:
        return {
            "status": self.status,
            "synchronized": self.synchronized,
            "reference": self.reference,
            "reference_id": self.reference_id,
            "stratum": self.stratum,
            "last_offset_s": self.last_offset_s,
            "rms_offset_s": self.rms_offset_s,
            "leap_status": self.leap_status,
            "evidence": self.evidence,
            "checked_at_ns": self.checked_at_ns,
            "tool": self.tool,
        }


def _parse_float(match: Optional[re.Match]) -> Optional[float]:
    if match is None:
        return None
    try:
        return float(match.group(1))
    except (TypeError, ValueError):
        return None


def parse_chrony_tracking(text: str) -> Optional[ClockSyncState]:
    """Interpreta ``chronyc tracking``.

    ``None`` significa que la salida no tiene el formato esperado. Un estado
    con ``synchronized=False`` es evidencia de holdover: chrony respondió y
    dijo explícitamente que no hay referencia utilizable.
    """

    if not text or "Leap status" not in text:
        return None

    leap_match = _LEAP_RE.search(text)
    if leap_match is None:
        return None
    leap = leap_match.group(1).strip()

    stratum_match = _STRATUM_RE.search(text)
    stratum = int(stratum_match.group(1)) if stratum_match else None

    reference_match = _REFERENCE_RE.search(text)
    reference_id = reference_match.group(1) if reference_match else None
    reference = None
    if reference_match and reference_match.group(2):
        reference = reference_match.group(2).strip()
    if reference is None:
        reference = reference_id

    normalized_reference = (reference_id or "").upper()
    has_reference = (
        normalized_reference not in ("", "00000000")
        and stratum is not None
        and 0 < stratum < 16
    )
    synchronized = leap.lower().startswith("normal") and has_reference

    return ClockSyncState(
        status="synced" if synchronized else "holdover",
        synchronized=synchronized,
        timestamp_source="agx_synced_system" if synchronized else "system_holdover",
        reference=reference,
        reference_id=reference_id,
        stratum=stratum,
        last_offset_s=_parse_float(_OFFSET_RE.search(text)),
        rms_offset_s=_parse_float(_RMS_RE.search(text)),
        leap_status=leap,
        evidence="chronyc_tracking_normal" if synchronized else "chronyc_tracking_unsynchronized",
        tool="chronyc",
    )


class ClockSyncMonitor:
    """Lee ``chronyc tracking`` con caché corta y tolerante a fallos."""

    def __init__(
        self,
        refresh_s: float = 10.0,
        runner: Optional[Callable[[], Optional[str]]] = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.refresh_s = float(refresh_s)
        self._runner = runner or self._run_chronyc
        self._clock = clock
        self._lock = threading.Lock()
        self._state: Optional[ClockSyncState] = None
        self._checked_at: Optional[float] = None

    @staticmethod
    def _run_chronyc() -> Optional[str]:
        try:
            process = subprocess.run(
                ["chronyc", "tracking"],
                capture_output=True,
                text=True,
                timeout=2.0,
            )
        except (OSError, subprocess.SubprocessError):
            return None
        if process.returncode != 0:
            return None
        return process.stdout

    def status(self) -> ClockSyncState:
        now = self._clock()
        with self._lock:
            if (
                self._state is not None
                and self._checked_at is not None
                and now - self._checked_at < self.refresh_s
            ):
                return self._state

            text = self._runner()
            state = parse_chrony_tracking(text) if text else None
            if state is None:
                state = ClockSyncState(
                    status="unknown",
                    synchronized=False,
                    timestamp_source="system",
                    evidence="chronyc_unavailable",
                    checked_at_ns=time.time_ns(),
                )
            else:
                state = ClockSyncState(
                    status=state.status,
                    synchronized=state.synchronized,
                    timestamp_source=state.timestamp_source,
                    reference=state.reference,
                    reference_id=state.reference_id,
                    stratum=state.stratum,
                    last_offset_s=state.last_offset_s,
                    rms_offset_s=state.rms_offset_s,
                    leap_status=state.leap_status,
                    evidence=state.evidence,
                    checked_at_ns=time.time_ns(),
                    tool=state.tool,
                )
            self._state = state
            self._checked_at = now
            return state
