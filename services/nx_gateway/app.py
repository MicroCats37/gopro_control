import asyncio
from contextlib import asynccontextmanager

import httpx
from fastapi import FastAPI, HTTPException, Query, WebSocket, WebSocketDisconnect
from pydantic import BaseModel, ConfigDict, Field

from gopro_api import CameraRegistry
from services.nx_gateway.sensor_bridge import RaspberrySensorBridge

registry = CameraRegistry()
sensor_bridge = RaspberrySensorBridge()


def _camera(camera_id: str):
    try:
        return registry.get(camera_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


# ---------------------------------------------------------------
# TRADUCCIÓN DE ERRORES DE LA CÁMARA A CÓDIGOS HTTP
# ---------------------------------------------------------------

_CONFLICT_MARKERS = (
    "no está conectada",
    "mientras graba",
    "mientras la gopro está grabando",
    "mientras stream está activo",
)


def _settings_error(exc: Exception) -> HTTPException:
    """Mapea un fallo de configuración de video a un error HTTP."""

    message = str(exc)

    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=message)

    if "mientras graba" in message:
        return HTTPException(status_code=409, detail=message)

    if "no está conectada" in message:
        return HTTPException(status_code=409, detail=message)

    if "Error configurando" in message or "no confirmó" in message:
        return HTTPException(status_code=400, detail=message)

    return HTTPException(status_code=502, detail=message)


def _media_error(exc: Exception) -> HTTPException:
    """Mapea un fallo de operación de media a un error HTTP."""

    message = str(exc)

    if isinstance(exc, ValueError):
        return HTTPException(status_code=400, detail=message)

    lowered = message.lower()

    if any(marker in lowered for marker in _CONFLICT_MARKERS):
        return HTTPException(status_code=409, detail=message)

    if isinstance(exc, httpx.HTTPStatusError):
        return HTTPException(
            status_code=502,
            detail=(
                f"La GoPro respondió "
                f"{exc.response.status_code}: {exc.response.text[:300]}"
            ),
        )

    if isinstance(exc, httpx.HTTPError):
        return HTTPException(status_code=502, detail=message)

    return HTTPException(status_code=502, detail=message)


# ---------------------------------------------------------------
# MODELOS DE ENTRADA
# ---------------------------------------------------------------

class VideoSettingsUpdate(BaseModel):
    """Cambio parcial de la configuración de video de una cámara."""

    model_config = ConfigDict(extra="forbid")

    resolution: str | None = Field(
        default=None,
        description="4K, 2.7K, 1080, 5K o 5.3K",
    )
    fps: int | None = Field(
        default=None,
        description="24, 30, 60, 120 o 240",
    )
    lens: str | None = Field(
        default=None,
        description="wide, linear, narrow o superview",
    )
    hypersmooth: str | None = Field(
        default=None,
        description="off, low, high, boost, standard o auto_boost",
    )
    gps: bool | None = Field(
        default=None,
        description="Activa o desactiva el GPS de la GoPro",
    )


class MediaTransferRequest(BaseModel):
    """Archivo de la cámara a transferir en streaming a la AGX."""

    model_config = ConfigDict(extra="forbid")

    path: str = Field(
        description="Path relativo en la GoPro, p.ej. 100GOPRO/GX010673.MP4",
    )


@asynccontextmanager
async def lifespan(_: FastAPI):
    yield
    await registry.shutdown()


app = FastAPI(
    title="NX Edge Gateway API",
    version="0.1.0",
    description=(
        "Gateway físico para GoPro y Raspberry. La AGX debe consumir esta API; "
        "el frontend no debería depender directamente de ella."
    ),
    lifespan=lifespan,
)


@app.get("/health")
async def health():
    return {
        "ok": True,
        "service": "nx-edge-gateway",
        "cameras": registry.camera_ids(),
    }


@app.get("/api/v1/cameras")
async def list_cameras():
    return registry.list()


@app.post("/api/v1/cameras/connect")
async def connect_all():
    return await registry.connect_all()


@app.post("/api/v1/cameras/disconnect")
async def disconnect_all():
    return await registry.disconnect_all()


@app.get("/api/v1/cameras/state")
async def state_all():
    return await registry.get_state_all()


@app.post("/api/v1/cameras/record/start")
async def record_start_all():
    return await registry.start_recording_all()


@app.post("/api/v1/cameras/record/stop")
async def record_stop_all():
    return await registry.stop_recording_all()


@app.post("/api/v1/cameras/{camera_id}/connect")
async def connect_camera(camera_id: str):
    return await _camera(camera_id).connect()


@app.post("/api/v1/cameras/{camera_id}/disconnect")
async def disconnect_camera(camera_id: str):
    return await _camera(camera_id).disconnect()


@app.get("/api/v1/cameras/{camera_id}/state")
async def camera_state(camera_id: str):
    return await _camera(camera_id).get_state()


@app.get("/api/v1/cameras/{camera_id}/battery")
async def camera_battery(camera_id: str):
    return await _camera(camera_id).get_battery_state()


@app.post("/api/v1/cameras/{camera_id}/record/start")
async def camera_record_start(camera_id: str):
    return await _camera(camera_id).start_recording()


@app.post("/api/v1/cameras/{camera_id}/record/stop")
async def camera_record_stop(camera_id: str):
    return await _camera(camera_id).stop_recording()


@app.post("/api/v1/cameras/{camera_id}/stream/start")
async def camera_stream_start(camera_id: str):
    try:
        return await _camera(camera_id).start_stream()
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/api/v1/cameras/{camera_id}/stream/stop")
async def camera_stream_stop(camera_id: str):
    return await _camera(camera_id).stop_stream()


@app.get("/api/v1/cameras/{camera_id}/stream/status")
async def camera_stream_status(camera_id: str):
    return await _camera(camera_id).get_stream_status()


# ---------------------------------------------------------------------------
# Configuración de video: lectura real de la cámara y aplicación de
# cambios parciales (merge + validación + relectura del estado real).
# ---------------------------------------------------------------------------

@app.get("/api/v1/cameras/{camera_id}/settings/video")
async def camera_video_settings(camera_id: str):
    controller = _camera(camera_id)

    try:
        return await controller.get_video_settings()
    except Exception as exc:
        raise _settings_error(exc) from exc


@app.put("/api/v1/cameras/{camera_id}/settings/video")
async def camera_video_settings_update(
    camera_id: str,
    payload: VideoSettingsUpdate,
):
    controller = _camera(camera_id)

    updates = payload.model_dump(exclude_unset=True, exclude_none=True)

    try:
        return await controller.apply_video_settings(updates)
    except Exception as exc:
        raise _settings_error(exc) from exc


# ---------------------------------------------------------------------------
# Media: listado, último archivo, metadata, borrado de un archivo y
# transferencia en streaming hacia la AGX.
# ---------------------------------------------------------------------------

@app.get("/api/v1/cameras/{camera_id}/media")
async def camera_media_list(
    camera_id: str,
    media_type: str = Query(default="all", alias="type"),
):
    controller = _camera(camera_id)

    try:
        return await controller.list_media_items(media_type=media_type)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.get("/api/v1/cameras/{camera_id}/media/latest")
async def camera_media_latest(
    camera_id: str,
    media_type: str = Query(default="video", alias="type"),
):
    controller = _camera(camera_id)

    try:
        return await controller.get_latest_media_item(media_type=media_type)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.get("/api/v1/cameras/{camera_id}/media/info")
async def camera_media_info(
    camera_id: str,
    path: str = Query(...),
):
    controller = _camera(camera_id)

    try:
        return await controller.get_media_info(path)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.delete("/api/v1/cameras/{camera_id}/media")
async def camera_media_delete(
    camera_id: str,
    path: str = Query(...),
):
    """Borra UN archivo de la cámara. Nunca borra todo el contenido."""

    controller = _camera(camera_id)

    try:
        return await controller.delete_media_file(path)
    except Exception as exc:
        raise _media_error(exc) from exc


@app.post("/api/v1/cameras/{camera_id}/media/transfer")
async def camera_media_transfer(
    camera_id: str,
    payload: MediaTransferRequest,
):
    """Transfiere un archivo GoPro -> NX -> AGX sin almacenarlo en la NX."""

    controller = _camera(camera_id)

    try:
        return await controller.transfer_media_to_agx(
            camera_id=camera_id,
            camera_file=payload.path,
        )
    except Exception as exc:
        raise _media_error(exc) from exc


@app.get("/api/v1/sensors/health")
async def sensors_health():
    return await sensor_bridge.health()


@app.websocket("/ws/cameras/{camera_id}/battery")
async def ws_camera_battery(websocket: WebSocket, camera_id: str):
    await websocket.accept()
    controller = registry.get(camera_id)

    try:
        while True:
            try:
                payload = await controller.get_battery_state()
            except Exception as exc:
                payload = {
                    "camera_id": camera_id,
                    "ok": False,
                    "error": type(exc).__name__,
                    "message": str(exc),
                }
            await websocket.send_json(payload)
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return


@app.websocket("/ws/batteries")
async def ws_batteries(websocket: WebSocket):
    await websocket.accept()

    try:
        while True:
            payload = await registry.get_battery_all()
            await websocket.send_json(payload)
            await asyncio.sleep(1.0)
    except WebSocketDisconnect:
        return


@app.websocket("/ws/sensors")
async def ws_sensors(websocket: WebSocket):
    """Proxy WebSocket Raspberry -> NX -> AGX."""
    await websocket.accept()

    try:
        async for payload in sensor_bridge.stream():
            await websocket.send_json(payload)
    except WebSocketDisconnect:
        return
