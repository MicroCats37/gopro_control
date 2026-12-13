"""API del worker del pantógrafo.

Es un servicio propio de la AGX (``uvicorn services.pantograph_worker.app:app``)
que el AGX Core consume: el Core le pide el estado, le ordena arrancar o
parar y le hace de proxy del feed MJPEG.
"""

from __future__ import annotations

import os
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import StreamingResponse

from services.pantograph_worker.calibration import (
    CalibrationError,
    PantographCalibration,
)
from services.pantograph_worker.config import (
    InvalidCameraConfigError,
    PantographCameraCatalog,
    UnknownCameraError,
)
from services.pantograph_worker.mjpeg import MIXED_CONTENT_TYPE, multipart_stream
from services.pantograph_worker.processing import build_processor
from services.pantograph_worker.reports import build_report_writer
from services.pantograph_worker.worker import PantographWorker, WorkerSource

DETECTOR_ENV = "PANTOGRAPH_DETECTOR"
SOURCE_FILE_ENV = "PANTOGRAPH_SOURCE_FILE"

app = FastAPI(
    title="Pantograph Worker API",
    version="0.1.0",
    description=(
        "Procesa la imagen de una cámara con GStreamer + Kornia y publica "
        "el resultado como feed MJPEG."
    ),
)

_catalog: PantographCameraCatalog | None = None
_workers: dict[str, PantographWorker] = {}


def catalog() -> PantographCameraCatalog:
    """Catálogo de cámaras permitidas (se carga una vez y se cachea)."""

    global _catalog
    if _catalog is None:
        _catalog = PantographCameraCatalog.load()
    return _catalog


def reset_catalog() -> None:
    """Olvida el catálogo cacheado (usado por las pruebas)."""

    global _catalog
    _catalog = None


def _source() -> WorkerSource:
    """Origen de los fotogramas: RTSP o, en pruebas, un fichero local."""

    path = os.getenv(SOURCE_FILE_ENV)
    if path:
        return WorkerSource.file(path)
    return WorkerSource.rtsp()


def _calibration(camera: object) -> PantographCalibration | None:
    """Carga la calibración de la cámara, si la tiene configurada.

    Un fichero que todavía no existe significa "sin calibrar": el worker
    sigue funcionando y la centralidad sale como ``unavailable``. Un
    fichero que existe pero no cumple el contrato es un error de
    configuración: se dice alto y claro en vez de seguir sin calibración y
    publicar centralidad ``unavailable`` sin explicar por qué.
    """

    path = getattr(camera, "calibration_file", None)
    if not path:
        return None

    target = Path(path)
    if not target.exists():
        return None

    try:
        return PantographCalibration.from_file(target)
    except CalibrationError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"calibración no válida para {getattr(camera, 'camera_id', '?')}: {exc}",
        ) from exc


def _worker(camera_id: str) -> PantographWorker:
    """Devuelve (o crea) el worker de una cámara permitida."""

    try:
        camera = catalog().get(camera_id)
    except UnknownCameraError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    worker = _workers.get(camera_id)
    if worker is None:
        detector_name = os.getenv(DETECTOR_ENV, "none")
        source = _source()
        calibration = _calibration(camera)

        worker = PantographWorker(
            camera,
            source=source,
            processor=build_processor(detector_name, calibration=calibration),
            calibration=calibration,
            report_writer=build_report_writer(
                camera.camera_id,
                source_kind=source.kind,
                source_ref=source.path or camera.rtsp_url,
            ),
        )
        _workers[camera_id] = worker

    return worker


@app.get("/health")
async def health() -> dict:
    return {
        "ok": True,
        "service": "pantograph-worker",
        "workers": {camera_id: worker.status_dict() for camera_id, worker in _workers.items()},
    }


@app.get("/api/v1/pantograph/cameras")
async def list_cameras() -> dict:
    try:
        cameras = catalog().list()
    except InvalidCameraConfigError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc

    return {"ok": True, "cameras": [camera.to_dict() for camera in cameras]}


@app.get("/api/v1/pantograph/{camera_id}/status")
async def pantograph_status(camera_id: str) -> dict:
    worker = _worker(camera_id)
    return {"ok": True, **worker.status_dict()}


@app.post("/api/v1/pantograph/{camera_id}/start")
async def pantograph_start(camera_id: str) -> dict:
    worker = _worker(camera_id)
    worker.start()
    return {
        "ok": True,
        "camera_id": camera_id,
        "running": worker.running,
        "message": "worker arrancado",
    }


@app.post("/api/v1/pantograph/{camera_id}/stop")
async def pantograph_stop(camera_id: str) -> dict:
    worker = _worker(camera_id)
    worker.stop()
    return {
        "ok": True,
        "camera_id": camera_id,
        "running": worker.running,
        "message": "worker parado",
    }


@app.get("/api/v1/pantograph/{camera_id}/video_feed")
async def pantograph_video_feed(camera_id: str) -> StreamingResponse:
    worker = _worker(camera_id)
    return StreamingResponse(
        multipart_stream(worker.store),
        media_type=MIXED_CONTENT_TYPE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )
