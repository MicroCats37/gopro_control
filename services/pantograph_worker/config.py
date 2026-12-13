"""Catálogo de cámaras permitidas para el worker del pantógrafo.

El navegador nunca manda una URL RTSP ni un comando de shell: el
``camera_id`` de la petición se resuelve contra este catálogo y la URL se
construye con la base y el path MediaMTX configurados aquí. Si el camera_id no
está en el catálogo, la petición se rechaza con 404.
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping
from urllib.parse import urlsplit

CAMERA_ID_PATTERN = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
MEDIAMTX_PATH_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,63}$")

DEFAULT_RTSP_BASE = "rtsp://127.0.0.1:8554"
DEFAULT_CAMERAS_FILE = Path("config") / "pantograph_cameras.json"
CAMERAS_FILE_ENV = "PANTOGRAPH_CAMERAS_FILE"
RTSP_BASE_ENV = "PANTOGRAPH_RTSP_BASE"

MIN_DIMENSION = 16
MAX_DIMENSION = 7680
MIN_FPS = 1
MAX_FPS = 120


class UnknownCameraError(LookupError):
    """El ``camera_id`` no pertenece al catálogo permitido."""


class InvalidCameraConfigError(ValueError):
    """El catálogo configurado no se puede usar."""


@dataclass(frozen=True)
class PantographCamera:
    """Una cámara permitida, con la URL RTSP ya resuelta.

    ``calibration_file`` es la calibración (ROI + eje de trabajo) que se
    exporta desde el frontend. Es opcional: sin calibración el worker
    publica el ángulo y no la centralidad.
    """

    camera_id: str
    rtsp_url: str
    width: int = 1280
    height: int = 720
    fps: int = 30
    enabled: bool = True
    description: str = ""
    calibration_file: str | None = None

    def to_dict(self) -> dict:
        return {
            "camera_id": self.camera_id,
            "rtsp_url": self.rtsp_url,
            "width": self.width,
            "height": self.height,
            "fps": self.fps,
            "enabled": self.enabled,
            "description": self.description,
            "calibration_file": self.calibration_file,
        }


def build_rtsp_url(base: str, path: str) -> str:
    """Construye la URL RTSP desde la base y el path MediaMTX configurados.

    El path se valida como un token plano: nada de ``..``, ni espacios, ni
    esquemas embebidos. Así una ruta configurada no puede redirigir el
    worker a otro host.
    """

    if not isinstance(path, str) or not MEDIAMTX_PATH_PATTERN.match(path):
        raise InvalidCameraConfigError(f"path MediaMTX no válido: {path!r}")

    if ".." in path.split("/"):
        raise InvalidCameraConfigError(f"path MediaMTX no válido: {path!r}")

    parts = urlsplit(base)
    if parts.scheme not in ("rtsp", "rtsps") or not parts.netloc:
        raise InvalidCameraConfigError(f"base RTSP no válida: {base!r}")

    return f"{parts.scheme}://{parts.netloc}/{path.strip('/')}"


def _bounded_int(value: object, *, name: str, minimum: int, maximum: int, default: int) -> int:
    if value is None:
        return default

    try:
        parsed = int(value)
    except (TypeError, ValueError) as exc:
        raise InvalidCameraConfigError(f"{name} no es un entero: {value!r}") from exc

    if parsed < minimum or parsed > maximum:
        raise InvalidCameraConfigError(f"{name} fuera de rango: {parsed}")

    return parsed


def _resolve_calibration_file(value: object, *, camera_id: str, base_dir: Path) -> str | None:
    """Resuelve la ruta de la calibración de una cámara.

    Una ruta relativa se resuelve contra el directorio del catálogo: así el
    catálogo y sus calibraciones pueden viajar juntos.
    """

    if value is None:
        return None

    if not isinstance(value, str) or not value.strip():
        raise InvalidCameraConfigError(
            f"calibration_file no es una ruta válida en {camera_id}"
        )

    candidate = Path(value)
    if candidate.is_absolute():
        return str(candidate)

    return str((base_dir / candidate).resolve())


def _camera_from_entry(
    camera_id: str,
    entry: object,
    rtsp_base: str,
    base_dir: Path | None = None,
) -> PantographCamera:
    if not isinstance(camera_id, str) or not CAMERA_ID_PATTERN.match(camera_id):
        raise InvalidCameraConfigError(f"camera_id no válido: {camera_id!r}")

    if not isinstance(entry, Mapping):
        raise InvalidCameraConfigError(f"la cámara {camera_id} no es un objeto")

    path = entry.get("mediamtx_path")
    if not isinstance(path, str) or not path:
        raise InvalidCameraConfigError(f"la cámara {camera_id} no define mediamtx_path")

    description = entry.get("description", "")
    if not isinstance(description, str):
        raise InvalidCameraConfigError(f"description no es texto en {camera_id}")

    return PantographCamera(
        camera_id=camera_id,
        rtsp_url=build_rtsp_url(rtsp_base, path),
        width=_bounded_int(
            entry.get("width"), name=f"width de {camera_id}", minimum=MIN_DIMENSION, maximum=MAX_DIMENSION, default=1280
        ),
        height=_bounded_int(
            entry.get("height"), name=f"height de {camera_id}", minimum=MIN_DIMENSION, maximum=MAX_DIMENSION, default=720
        ),
        fps=_bounded_int(
            entry.get("fps"), name=f"fps de {camera_id}", minimum=MIN_FPS, maximum=MAX_FPS, default=30
        ),
        enabled=bool(entry.get("enabled", True)),
        description=description,
        calibration_file=_resolve_calibration_file(
            entry.get("calibration_file"),
            camera_id=camera_id,
            base_dir=base_dir or Path("."),
        ),
    )


class PantographCameraCatalog:
    """Conjunto de cámaras permitidas para el worker del pantógrafo."""

    def __init__(self, cameras: Mapping[str, PantographCamera]) -> None:
        self._cameras = dict(cameras)

    @property
    def cameras(self) -> dict[str, PantographCamera]:
        return dict(self._cameras)

    def list(self) -> list[PantographCamera]:
        return list(self._cameras.values())

    def enabled(self) -> list[PantographCamera]:
        return [camera for camera in self._cameras.values() if camera.enabled]

    def get(self, camera_id: str) -> PantographCamera:
        """Devuelve la cámara permitida o lanza ``UnknownCameraError``."""

        try:
            return self._cameras[camera_id]
        except (KeyError, TypeError):
            raise UnknownCameraError(f"cámara no permitida: {camera_id!r}") from None

    @classmethod
    def from_mapping(
        cls,
        payload: Mapping[str, object],
        *,
        base_dir: Path | None = None,
    ) -> "PantographCameraCatalog":
        if not isinstance(payload, Mapping):
            raise InvalidCameraConfigError("el catálogo debe ser un objeto JSON")

        rtsp_base = payload.get("rtsp_base") or os.getenv(RTSP_BASE_ENV) or DEFAULT_RTSP_BASE
        if not isinstance(rtsp_base, str):
            raise InvalidCameraConfigError("rtsp_base debe ser texto")

        raw_cameras = payload.get("cameras")
        if not isinstance(raw_cameras, Mapping) or not raw_cameras:
            raise InvalidCameraConfigError("el catálogo no define ninguna cámara")

        cameras: dict[str, PantographCamera] = {}
        for camera_id, entry in raw_cameras.items():
            cameras[camera_id] = _camera_from_entry(
                camera_id,
                entry,
                rtsp_base,
                base_dir,
            )

        return cls(cameras)

    @classmethod
    def from_file(cls, path: str | Path) -> "PantographCameraCatalog":
        target = Path(path)
        try:
            payload = json.loads(target.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise InvalidCameraConfigError(f"no existe el catálogo: {target}") from exc
        except json.JSONDecodeError as exc:
            raise InvalidCameraConfigError(f"el catálogo no es JSON válido: {target}") from exc

        return cls.from_mapping(payload, base_dir=target.parent)

    @classmethod
    def load(cls, path: str | Path | None = None) -> "PantographCameraCatalog":
        """Carga el catálogo del disco (ruta explícita o variable de entorno)."""

        resolved = path or os.getenv(CAMERAS_FILE_ENV) or DEFAULT_CAMERAS_FILE
        return cls.from_file(resolved)
