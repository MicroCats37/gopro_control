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
from pydantic import BaseModel

from services.pantograph_worker.calibration import (
    CalibrationError,
    PantographCalibration,
)
from services.pantograph_worker.config import (
    InvalidCameraConfigError,
    PantographCameraCatalog,
    UnknownCameraError,
)
from services.pantograph_worker.gstreamer_source import (
    build_file_pipeline,
    build_rtsp_pipeline,
    probe_pipeline,
    probe_video_codec,
)
from services.pantograph_worker.mjpeg import MIXED_CONTENT_TYPE, multipart_stream
from services.pantograph_worker.processing import build_processor
from services.pantograph_worker.reports import build_report_writer
from services.pantograph_worker.worker import PantographWorker, WorkerSource

DETECTOR_ENV = "PANTOGRAPH_DETECTOR"
SOURCE_FILE_ENV = "PANTOGRAPH_SOURCE_FILE"
DOUBLE_EDGE_THICKNESS_ENV = "PANTOGRAPH_DOUBLE_EDGE_THICKNESS_PX"
DOUBLE_EDGE_TOLERANCE_ENV = "PANTOGRAPH_DOUBLE_EDGE_TOLERANCE_PX"
DOUBLE_EDGE_MIN_SUPPORT_ENV = "PANTOGRAPH_DOUBLE_EDGE_MIN_SUPPORT"
DOUBLE_EDGE_AMBIGUITY_ENV = "PANTOGRAPH_DOUBLE_EDGE_AMBIGUITY_MARGIN"
DOUBLE_EDGE_GRADIENT_ENV = "PANTOGRAPH_DOUBLE_EDGE_GRADIENT_THRESHOLD"
DOUBLE_EDGE_DARK_CONTRAST_ENV = "PANTOGRAPH_DOUBLE_EDGE_DARK_CONTRAST_REFERENCE"
DOUBLE_EDGE_STRIP_ROI_ENV = "PANTOGRAPH_DOUBLE_EDGE_STRIP_ROI"


def _optional_float(name: str) -> float | None:
    """Lee un umbral opcional del entorno; vacío o inválido significa default."""

    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return float(raw)
    except ValueError as exc:
        raise HTTPException(
            status_code=500,
            detail=f"{name} no es un número: {raw!r}",
        ) from exc


def _detector_kwargs(detector_name: str) -> dict:
    """Umbrales opcionales del detector de doble borde.

    Los defaults del detector se mantienen si la variable no está definida, así
    que el servicio no cambia de comportamiento por añadir esta opción.
    """

    if detector_name != "kornia-double-edge":
        return {}

    kwargs: dict = {
        "expected_thickness_px": 37.0,
        "thickness_tolerance_px": 6.0,
        "gradient_threshold": 0.06,
        "min_support_fraction": 0.08,
        "ambiguity_margin": 0.05,
        "dark_contrast_reference": 0.04,
        "strip_roi": (420, 140, 940, 285),
    }
    mapping = {
        "expected_thickness_px": DOUBLE_EDGE_THICKNESS_ENV,
        "thickness_tolerance_px": DOUBLE_EDGE_TOLERANCE_ENV,
        "min_support_fraction": DOUBLE_EDGE_MIN_SUPPORT_ENV,
        "ambiguity_margin": DOUBLE_EDGE_AMBIGUITY_ENV,
        "gradient_threshold": DOUBLE_EDGE_GRADIENT_ENV,
        "dark_contrast_reference": DOUBLE_EDGE_DARK_CONTRAST_ENV,
    }
    for parameter, variable in mapping.items():
        value = _optional_float(variable)
        if value is not None:
            kwargs[parameter] = value
    roi_mapping = {"strip_roi": DOUBLE_EDGE_STRIP_ROI_ENV}
    for parameter, variable in roi_mapping.items():
        raw = os.getenv(variable)
        if not raw:
            continue
        try:
            values = tuple(int(part.strip()) for part in raw.split(","))
        except ValueError as exc:
            raise HTTPException(
                status_code=500,
                detail=f"{variable} debe ser x1,y1,x2,y2: {raw!r}",
            ) from exc
        if len(values) != 4:
            raise HTTPException(
                status_code=500,
                detail=f"{variable} debe tener 4 enteros: {raw!r}",
            )
        kwargs[parameter] = values
    return kwargs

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


class StartRequest(BaseModel):
    """Cuerpo opcional de arranque.

    ``source_file`` reemplaza el origen RTSP por un fichero local (procesar
    un clip del catálogo). ``calibration`` lleva el ROI + eje de trabajo que
    el operador dibujó en el frontend, para no depender de un fichero.
    """

    source_file: str | None = None
    calibration: dict | None = None


class CamTestRequest(BaseModel):
    """Cuerpo del preflight de una fuente (``camtest``)."""

    source: str = "rtsp"
    source_file: str | None = None
    timeout_ms: int = 10_000


def _calibration_from_payload(payload: object) -> PantographCalibration:
    """Valida una calibración enviada por la petición (schema v1)."""

    try:
        return PantographCalibration.from_dict(payload)
    except CalibrationError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"calibración no válida: {exc}",
        ) from exc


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


def _worker(
    camera_id: str,
    *,
    source_file: str | None = None,
    calibration: PantographCalibration | None = None,
) -> PantographWorker:
    """Devuelve (o crea) el worker de una cámara permitida.

    ``source_file`` reemplaza el origen RTSP por un fichero local (procesar
    un clip del catálogo). Si ya existía un worker con otro origen, se para
    y se reconstruye para que la cámara procese el clip pedido.
    """

    try:
        camera = catalog().get(camera_id)
    except UnknownCameraError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    worker = _workers.get(camera_id)
    if worker is not None and source_file is not None:
        if worker.source.kind != "file" or worker.source.path != source_file:
            worker.stop()
            _workers.pop(camera_id, None)
            worker = None

    if worker is None:
        configured_detector = os.getenv(DETECTOR_ENV, "none")
        detector_name = (
            "kornia-double-edge"
            if configured_detector == "kornia-contact-strip"
            else configured_detector
        )
        source = WorkerSource.file(source_file) if source_file else _source()
        loaded = calibration if calibration is not None else _calibration(camera)

        worker = PantographWorker(
            camera,
            source=source,
            processor=build_processor(
                detector_name,
                calibration=loaded,
                **_detector_kwargs(detector_name),
            ),
            calibration=loaded,
            report_writer=build_report_writer(
                camera.camera_id,
                source_kind=source.kind,
                source_ref=source.path or camera.rtsp_url,
            ),
        )
        _workers[camera_id] = worker
    elif calibration is not None:
        worker.set_calibration(calibration)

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
async def pantograph_start(camera_id: str, request: StartRequest | None = None) -> dict:
    source_file = request.source_file if request else None
    calibration = (
        _calibration_from_payload(request.calibration)
        if request and request.calibration is not None
        else None
    )

    worker = _worker(camera_id, source_file=source_file, calibration=calibration)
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


@app.post("/api/v1/pantograph/{camera_id}/camtest")
async def pantograph_camtest(camera_id: str, request: CamTestRequest) -> dict:
    """Valida una fuente (fichero o RTSP) sin arrancar el worker.

    Corre la cadena GStreamer acotada (depayload/parse/decodificación) con
    el decodificador por software, sin GPU ni detector, y devuelve lo
    observado. No toca ``_workers``.
    """

    try:
        camera = catalog().get(camera_id)
    except UnknownCameraError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    if request.source not in ("rtsp", "file"):
        raise HTTPException(
            status_code=422, detail=f"fuente no soportada: {request.source}"
        )

    timeout_s = max(1.0, min(request.timeout_ms / 1000.0, 30.0))

    if request.source == "file":
        if not request.source_file:
            raise HTTPException(
                status_code=422, detail="source_file es obligatorio en modo fichero"
            )
        codec = probe_video_codec(request.source_file)
        pipeline = build_file_pipeline(
            request.source_file, width=camera.width, height=camera.height
        )
    else:
        codec = "h264"
        pipeline = build_rtsp_pipeline(camera)

    observed = probe_pipeline(pipeline, timeout_s=timeout_s)

    return {
        "ok": observed["error"] is None and observed["frames"] > 0,
        "camera_id": camera_id,
        "source": request.source,
        "codec": codec,
        "observed": {
            "frames": observed["frames"],
            "fps": observed["fps"],
            "width": observed["width"],
            "height": observed["height"],
        },
        "error": observed["error"],
    }


@app.get("/api/v1/pantograph/{camera_id}/video_feed")
async def pantograph_video_feed(camera_id: str) -> StreamingResponse:
    worker = _worker(camera_id)
    return StreamingResponse(
        multipart_stream(worker.store),
        media_type=MIXED_CONTENT_TYPE,
        headers={"Cache-Control": "no-store, no-cache, must-revalidate", "Pragma": "no-cache"},
    )
